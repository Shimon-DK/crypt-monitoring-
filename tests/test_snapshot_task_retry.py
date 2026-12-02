from unittest.mock import ANY, Mock

import pytest
import requests
from celery.exceptions import Retry
from django.core.exceptions import ValidationError
from django.db import DatabaseError, IntegrityError, OperationalError
from rest_framework.exceptions import ValidationError as APIValidationError

from crypto.models import CoinPrice, Snapshot
from crypto.tasks import _is_temporary, collect_snapshot
from providers import CoinGeckoProvider, CoinMarketCapProvider

pytestmark = pytest.mark.usefixtures("snapshot_lease")


def http_error(code):
    response = requests.Response()
    response.status_code = code
    return requests.exceptions.HTTPError("Ошибка HTTP", response=response)


@pytest.mark.parametrize(
    "error, expected",
    [
        (requests.exceptions.Timeout(), True),
        (requests.exceptions.ConnectionError(), True),
        *[(http_error(code), True) for code in (429, 500, 599)],
        *[(http_error(code), False) for code in (200, 400, 408, 499, 600)],
        (requests.exceptions.HTTPError(), False),
        (requests.exceptions.RequestException(), False),
        (ValidationError("Некорректные данные"), False),
        (DatabaseError(), False),
        (RuntimeError(), False),
    ],
)
def test_temporary_error_classification(error, expected):
    assert _is_temporary(error) is expected


@pytest.fixture
def collection_call(monkeypatch):
    operation = Mock()
    monkeypatch.setattr("crypto.tasks.collect_market_snapshot", operation)
    return operation


def test_retry_configuration_is_explicit():
    # Celery добавляет параметры shared_task в динамически созданный класс.
    assert getattr(collect_snapshot, "retry_backoff") == 15
    assert getattr(collect_snapshot, "retry_backoff_max") == 60
    assert getattr(collect_snapshot, "retry_jitter") is False
    assert collect_snapshot.max_retries == 3
    assert not getattr(collect_snapshot, "autoretry_for", ())


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.Timeout("Таймаут"),
        requests.exceptions.ConnectTimeout("Таймаут соединения"),
        requests.exceptions.ReadTimeout("Таймаут чтения"),
        requests.exceptions.ConnectionError("Нет соединения"),
        *[http_error(code) for code in [429, 500, 502, 503, 504, 599]],
    ],
)
def test_temporary_request_error_retries(collection_call, error):
    collection_call.side_effect = error

    with pytest.raises(Retry) as raised:
        collect_snapshot.apply(kwargs={"source": "coingecko", "top": 7}, throw=True)

    assert raised.value.exc is error
    # celery-types принимает sig в Retry.__init__, но не объявляет атрибут.
    signature = getattr(raised.value, "sig")
    assert signature.kwargs == {"source": "coingecko", "top": 7}
    assert signature.options["retries"] == 1
    assert raised.value.when == 15
    collection_call.assert_called_once_with(
        source="coingecko", top=7, retry_requests=False, persistence_guard=ANY
    )


@pytest.mark.parametrize(
    "error",
    [
        *[http_error(code) for code in [400, 401, 403, 404, 405, 408, 422, 499, 600]],
        requests.exceptions.HTTPError("Нет статуса HTTP"),
        requests.exceptions.RequestException("Неопределенная ошибка запроса"),
        requests.exceptions.InvalidURL("Некорректный URL"),
        ValidationError("Некорректные данные"),
        APIValidationError("Некорректные параметры API"),
        DatabaseError("Ошибка БД"),
        OperationalError("Нет соединения с PostgreSQL"),
        IntegrityError("Нарушено ограничение БД"),
        ValueError("Некорректное значение"),
        TypeError("Некорректный тип"),
        KeyError("Нет поля"),
        RuntimeError("Ошибка программы"),
    ],
)
def test_permanent_error_fails_without_retry(collection_call, error):
    collection_call.side_effect = error

    result = collect_snapshot.apply(throw=False)

    assert result.state == "FAILURE"
    assert isinstance(result.result, type(error))
    collection_call.assert_called_once()


@pytest.mark.parametrize("retries, expected", [(0, 15), (1, 30), (2, 60), (10, 60)])
def test_exponential_countdown_without_jitter(
    collection_call, monkeypatch, retries, expected
):
    collection_call.side_effect = requests.exceptions.Timeout("Таймаут")
    monkeypatch.setattr(collect_snapshot, "max_retries", 20)
    random_delay = Mock(side_effect=AssertionError("Случайная задержка запрещена"))
    monkeypatch.setattr("celery.utils.time.random.randrange", random_delay)

    with pytest.raises(Retry) as raised:
        collect_snapshot.apply(retries=retries, throw=True)

    assert raised.value.when == expected
    random_delay.assert_not_called()


def test_four_failed_attempts_exhaust_three_retries(collection_call):
    collection_call.side_effect = requests.exceptions.Timeout("Таймаут")

    result = collect_snapshot.apply(throw=False)

    assert result.state == "FAILURE"
    assert isinstance(result.result, requests.exceptions.Timeout)
    assert collection_call.call_count == 4


def test_retry_keeps_successful_json_result(collection_call, monkeypatch):
    expected = {"snapshot_id": 42, "coins_count": 4}
    collection_call.side_effect = [requests.exceptions.Timeout("Таймаут"), expected]
    # Unit-тест возвращает вымышленный id; commit и настоящий refresh проверяются
    # отдельно на PostgreSQL/Redis в test_collect_snapshot.py.
    refresh = Mock()
    commit = Mock(side_effect=lambda callback: callback())
    monkeypatch.setattr("crypto.tasks.refresh_analytics", refresh)
    monkeypatch.setattr("crypto.tasks.transaction.on_commit", commit)

    result = collect_snapshot.apply(throw=False)

    assert result.state == "SUCCESS"
    assert result.get() == expected
    assert collection_call.call_count == 2
    commit.assert_called_once()
    refresh.assert_called_once_with(42, ensure_owned=ANY)


@pytest.mark.parametrize("provider_class", [CoinGeckoProvider, CoinMarketCapProvider])
@pytest.mark.parametrize("code", [400, 429, 503])
def test_single_request_mode_keeps_original_http_error(
    monkeypatch, provider_class, code
):
    error = http_error(code)
    response = Mock()
    response.raise_for_status.side_effect = error
    fetch = Mock(return_value=response)
    monkeypatch.setattr("providers.requests.get", fetch)
    sleep = Mock(side_effect=AssertionError("Локальные повторы запрещены"))
    monkeypatch.setattr("providers.time.sleep", sleep)
    provider = provider_class(api_key="test-key", retry_requests=False)

    with pytest.raises(requests.exceptions.HTTPError) as raised:
        provider.get_assets()

    assert raised.value is error
    assert raised.value.response.status_code == code
    fetch.assert_called_once()
    sleep.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_retry_after_network_failure_leaves_no_partial_snapshot(monkeypatch, assets):
    fetch = Mock(side_effect=[requests.exceptions.Timeout("Таймаут"), assets])
    monkeypatch.setattr("providers.CoinGeckoProvider._get_assets", fetch)

    with pytest.raises(Retry):
        collect_snapshot.apply(kwargs={"source": "coingecko"}, throw=True)

    assert fetch.call_count == 1
    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()

    result = collect_snapshot.apply(
        kwargs={"source": "coingecko"}, retries=1, throw=True
    ).get()

    assert result == {"snapshot_id": Snapshot.objects.get().pk, "coins_count": 4}
    assert CoinPrice.objects.count() == 4
    assert fetch.call_count == 2
