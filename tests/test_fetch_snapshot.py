from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from kombu.exceptions import OperationalError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

TASK_ID = "64d5874d-1dd6-4a7d-89ab-20200c398da6"


@pytest.fixture
def enqueue(monkeypatch):
    submit = Mock(return_value=SimpleNamespace(id=TASK_ID))
    monkeypatch.setattr("crypto.tasks.collect_snapshot.delay", submit)
    forbidden = Mock(side_effect=AssertionError("Синхронный сбор запрещен"))
    monkeypatch.setattr("crypto.tasks.collect_snapshot.run", forbidden)
    monkeypatch.setattr("crypto.tasks.collect_snapshot.apply", forbidden)
    monkeypatch.setattr("crypto.snapshot_service.collect_market_snapshot", forbidden)
    monkeypatch.setattr("psycopg2.connect", forbidden)
    monkeypatch.setattr("socket.socket.connect", forbidden)
    return submit


@pytest.mark.parametrize(
    "arguments, source",
    [
        ((), "cmc"),
        (("--source", "cmc"), "cmc"),
        (("--source", "coingecko"), "coingecko"),
    ],
)
def test_command_enqueues_and_prints_task_id(enqueue, arguments, source):
    output = StringIO()

    call_command("fetch_snapshot", *arguments, stdout=output)

    enqueue.assert_called_once_with(source=source, top=3)
    assert output.getvalue().strip() == f"Задача поставлена в очередь: {TASK_ID}"


@pytest.mark.parametrize("programmatic", [False, True])
def test_invalid_source_never_reaches_queue(enqueue, programmatic):
    arguments = () if programmatic else ("--source", "invalid")
    options = {"source": "invalid"} if programmatic else {}
    with pytest.raises(CommandError):
        call_command("fetch_snapshot", *arguments, stdout=StringIO(), **options)
    enqueue.assert_not_called()


def test_publisher_does_not_require_worker_provider_key(enqueue, monkeypatch):
    monkeypatch.delenv("COINMARKETCAP_API_KEY", raising=False)

    call_command("fetch_snapshot", stdout=StringIO())

    enqueue.assert_called_once_with(source="cmc", top=3)


@pytest.mark.parametrize(
    "error_class", [OperationalError, RedisConnectionError, RedisTimeoutError, OSError]
)
def test_queue_failure_is_safe_and_has_no_success_output(enqueue, error_class):
    error = error_class("Тестовая ошибка с внутренними деталями")
    enqueue.side_effect = error
    output = StringIO()

    with pytest.raises(CommandError) as raised:
        call_command("fetch_snapshot", stdout=output)

    assert str(raised.value) == "Не удалось поставить сбор снимка в очередь."
    assert raised.value.__cause__ is error
    assert output.getvalue() == ""
    enqueue.assert_called_once()


@pytest.mark.parametrize("cause_class", [RedisConnectionError, RedisTimeoutError])
def test_celery_reconnect_runtime_error_is_safe(enqueue, cause_class):
    error = RuntimeError("Ошибка переподключения Celery")
    error.__cause__ = cause_class("Внутренние детали Redis")
    enqueue.side_effect = error

    with pytest.raises(CommandError, match="Не удалось поставить"):
        call_command("fetch_snapshot", stdout=StringIO())

    enqueue.assert_called_once()


def test_programming_error_is_not_hidden(enqueue):
    error = RuntimeError("Ошибка программы")
    enqueue.side_effect = error

    with pytest.raises(RuntimeError) as raised:
        call_command("fetch_snapshot", stdout=StringIO())

    assert raised.value is error


def test_repeated_command_calls_publish_independent_tasks(enqueue):
    for _ in range(2):
        call_command("fetch_snapshot", source="coingecko", stdout=StringIO())

    assert enqueue.call_count == 2
    assert all(
        call.kwargs == {"source": "coingecko", "top": 3}
        for call in enqueue.call_args_list
    )
