from datetime import UTC, datetime, timedelta
from math import inf, nextafter
from urllib.parse import parse_qs, urlsplit

import pytest
from django.db import connection
from django.http import QueryDict
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.settings import api_settings
from rest_framework.test import APIClient

from crypto.filters import CoinPriceFilterSet
from crypto.models import CoinPrice, Snapshot

pytestmark = pytest.mark.django_db

TIMESTAMP = datetime(2026, 10, 9, 12, 0, tzinfo=UTC)
EMPTY_PAGE: dict[str, object] = {
    "next": None,
    "previous": None,
    "results": [],
}


def test_django_filter_backend_is_configured_globally():
    assert DjangoFilterBackend in api_settings.DEFAULT_FILTER_BACKENDS


@pytest.fixture(autouse=True)
def isolated_postgresql_database(db):
    assert connection.vendor == "postgresql"
    assert connection.settings_dict["NAME"] == "test_crypt_monitoring"
    assert not connection.settings_dict["TEST"].get("MIRROR")
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_database()")
        assert cursor.fetchone()[0] == "test_crypt_monitoring"


@pytest.fixture
def api_client():
    return APIClient()


@pytest.fixture
def coin_factory():
    def create_coin(snapshot, *, price=150.0, symbol="BTC"):
        return CoinPrice.objects.create(
            snapshot=snapshot,
            name=symbol,
            symbol=symbol,
            price=price,
            change_24h=-2.0,
            total_volume=100.0,
            market_cap=1000.0,
        )

    return create_coin


@pytest.fixture
def history(coin_factory):
    latest = Snapshot.objects.create(created_at=TIMESTAMP + timedelta(days=2))
    oldest = Snapshot.objects.create(created_at=TIMESTAMP)
    middle = Snapshot.objects.create(created_at=TIMESTAMP + timedelta(days=1))
    tied = Snapshot.objects.create(created_at=middle.created_at)
    latest_coin = coin_factory(latest, price=50_000.0)
    return [
        coin_factory(oldest, price=0.0),
        coin_factory(oldest, price=50.0, symbol="ETH"),
        coin_factory(oldest, price=100.0, symbol="WBTC"),
        coin_factory(middle, price=100.0, symbol="btc"),
        coin_factory(middle, price=500.0, symbol="ETH"),
        coin_factory(tied, price=1000.0, symbol="bTc"),
        latest_coin,
    ]


@pytest.mark.parametrize(
    ("params", "indices"),
    [
        ({"min_price": "100"}, [2, 3, 4, 5, 6]),
        ({"max_price": "100"}, [0, 1, 2, 3]),
        ({"min_price": "100", "max_price": "1000"}, [2, 3, 4, 5]),
        ({"min_price": "50", "max_price": "500"}, [1, 2, 3, 4]),
        ({"min_price": "100", "max_price": "100"}, [2, 3]),
        ({"min_price": "0"}, [0, 1, 2, 3, 4, 5, 6]),
        ({"max_price": "0"}, [0]),
        ({"min_price": "0", "max_price": "0"}, [0]),
        ({"min_price": "1e2", "max_price": "1e3"}, [2, 3, 4, 5]),
        ({"min_price": "50.5", "max_price": "100.5"}, [2, 3]),
        ({"min_price": "100000"}, []),
    ],
)
def test_inclusive_price_ranges_preserve_history_order(
    api_url, api_client, history, params, indices
):
    response = api_client.get(api_url("coin-history-list"), params)

    assert response.status_code == 200
    body = response.json()
    assert set(body) == set(EMPTY_PAGE)
    assert "count" not in body
    assert body["next"] is None
    assert body["previous"] is None
    assert [row["id"] for row in body["results"]] == [
        history[index].pk for index in indices
    ]


@pytest.mark.parametrize("symbol", ["BTC", "btc", "bTc"])
def test_symbol_and_price_filters_exclude_wrapped_coin(
    api_url, api_client, history, symbol
):
    response = api_client.get(
        api_url("coin-history-list"),
        {"symbol": symbol, "min_price": "100", "max_price": "1000"},
    )

    assert response.status_code == 200
    assert "count" not in response.json()
    assert [row["id"] for row in response.json()["results"]] == [
        history[3].pk,
        history[5].pk,
    ]
    assert {row["snapshot"] for row in response.json()["results"]} == {
        history[3].snapshot_id,
        history[5].snapshot_id,
    }


def test_filtered_response_keeps_exact_fields(api_url, api_client, history):
    response = api_client.get(
        api_url("coin-history-list"),
        {"symbol": "BTC", "min_price": "100", "max_price": "100"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "next": None,
        "previous": None,
        "results": [
            {
                "id": history[3].pk,
                "snapshot": history[3].snapshot_id,
                "created_at": "2026-10-10T12:00:00Z",
                "name": "btc",
                "symbol": "btc",
                "price": 100.0,
                "change_24h": -2.0,
                "total_volume": 100.0,
                "market_cap": 1000.0,
            }
        ],
    }


@pytest.mark.parametrize("bound", ["min_price", "max_price"])
@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("-1", "Значение должно быть не меньше 0."),
        ("-0.5", "Значение должно быть не меньше 0."),
        ("-1e-9999", "Значение должно быть не меньше 0."),
        ("abc", "Введите конечное число."),
        ("NaN", "Введите конечное число."),
        ("nan", "Введите конечное число."),
        ("Infinity", "Введите конечное число."),
        ("-Infinity", "Введите конечное число."),
        ("inf", "Введите конечное число."),
        ("-inf", "Введите конечное число."),
        ("1e309", "Введите конечное число."),
        ("", "Введите конечное число."),
        (" ", "Введите конечное число."),
        ("null", "Введите конечное число."),
        ("1" * 1001, "Число записано слишком длинной строкой."),
    ],
)
def test_invalid_bounds_return_russian_errors_without_sql(
    api_url, api_client, bound, value, message, django_assert_num_queries
):
    with django_assert_num_queries(0):
        response = api_client.get(api_url("coin-history-list"), {bound: value})

    assert response.status_code == 400
    assert response.json() == {
        "error": f"{bound}: {message}",
        "code": "validation_error",
    }


@pytest.mark.parametrize(
    ("min_price", "max_price"),
    [
        ("101", "100"),
        ("1e-9999", "0"),
        ("100.00000000000000001", "100"),
    ],
)
def test_reversed_range_is_invalid(
    api_url, api_client, django_assert_num_queries, min_price, max_price
):
    with django_assert_num_queries(0):
        response = api_client.get(
            api_url("coin-history-list"),
            {"min_price": min_price, "max_price": max_price},
        )

    assert response.status_code == 400
    assert response.json() == {
        "error": "max_price: Значение max_price должно быть не меньше min_price.",
        "code": "validation_error",
    }


@pytest.mark.parametrize(
    ("price", "bound", "value", "included"),
    [
        (100.0, "min_price", "100.00000000000000001", False),
        (nextafter(100.0, inf), "min_price", "100.00000000000000001", True),
        (100.0, "max_price", "99.99999999999999999", False),
        (nextafter(100.0, -inf), "max_price", "99.99999999999999999", True),
        (0.0, "min_price", "1e-9999", False),
        (nextafter(0.0, inf), "min_price", "1e-9999", True),
        (0.0, "max_price", "1e-9999", True),
        (nextafter(0.0, inf), "max_price", "1e-9999", False),
        (0.1, "min_price", "0.1", True),
        (0.1, "max_price", "0.1", False),
        (0.3, "min_price", "0.3", False),
        (0.3, "max_price", "0.3", True),
        (1.0, "max_price", "1e100", True),
        (1.0, "min_price", "1e100", False),
    ],
)
def test_bounds_compare_exactly_with_stored_float(
    api_url,
    api_client,
    coin_factory,
    django_assert_num_queries,
    price,
    bound,
    value,
    included,
):
    coin = coin_factory(Snapshot.objects.create(), price=price)

    with django_assert_num_queries(1):
        response = api_client.get(api_url("coin-history-list"), {bound: value})

    assert response.status_code == 200
    body = response.json()
    assert "count" not in body
    assert [row["id"] for row in body["results"]] == ([coin.pk] if included else [])


@pytest.mark.parametrize(
    ("price", "value", "included"),
    [(0.0, "-0", True), (0.5, "0.5", True), (0.1, "0.1", False)],
)
def test_equal_fractional_bounds_are_valid(
    api_url, api_client, coin_factory, price, value, included
):
    coin = coin_factory(Snapshot.objects.create(), price=price)

    response = api_client.get(
        api_url("coin-history-list"), {"min_price": value, "max_price": value}
    )

    assert response.status_code == 200
    assert [row["id"] for row in response.json()["results"]] == (
        [coin.pk] if included else []
    )


@pytest.mark.parametrize(
    "params",
    [
        {"min_price": ["100", "200"]},
        {"max_price": ["100", "200"]},
        {"min_price": ["100", "100"]},
        {"min_price": ["", "100"]},
        {"max_price": ["", ""]},
        {"min_price": ["0", "1"], "max_price": ["100", "200"]},
    ],
)
def test_repeated_price_parameters_are_invalid(
    api_url, api_client, params, django_assert_num_queries
):
    with django_assert_num_queries(0):
        response = api_client.get(api_url("coin-history-list"), params)

    assert response.status_code == 400
    assert response.json() == {
        "error": "; ".join(
            f"{bound}: Параметр должен быть передан только один раз."
            for bound in params
        ),
        "code": "validation_error",
    }


def test_repeated_bound_takes_priority_over_invalid_values(
    api_url, api_client, django_assert_num_queries
):
    with django_assert_num_queries(0):
        response = api_client.get(
            api_url("coin-history-list"),
            {"min_price": ["invalid", "-1"], "max_price": "invalid"},
        )

    assert response.status_code == 400
    assert response.json() == {
        "error": "min_price: Параметр должен быть передан только один раз.",
        "code": "validation_error",
    }


def test_filtered_pagination_keeps_all_parameters(api_url, api_client, coin_factory):
    coins = []
    for index in range(25):
        snapshot = Snapshot.objects.create(
            created_at=TIMESTAMP + timedelta(minutes=index)
        )
        coin_factory(snapshot, price=50.0, symbol="LOW")
        coin_factory(snapshot, price=150.0, symbol="WBTC")
        coins.append(coin_factory(snapshot, symbol=("BTC", "btc", "bTc")[index % 3]))
        coin_factory(snapshot, price=250.0, symbol="HIGH")
    params = {"symbol": "bTc", "min_price": "100", "max_price": "200"}

    first = api_client.get(api_url("coin-history-list"), params)

    assert first.status_code == 200
    first_body = first.json()
    assert "count" not in first_body
    assert first_body["previous"] is None
    assert [row["id"] for row in first_body["results"]] == [
        coin.pk for coin in coins[:10]
    ]
    next_params = parse_qs(urlsplit(first_body["next"]).query)
    assert "cursor" in next_params and "page" not in next_params
    assert {key: value for key, value in next_params.items() if key != "cursor"} == {
        name: [value] for name, value in params.items()
    }

    second = api_client.get(first_body["next"])

    assert second.status_code == 200
    second_body = second.json()
    assert "count" not in second_body
    assert second_body["next"] is not None
    assert [row["id"] for row in second_body["results"]] == [
        coin.pk for coin in coins[10:20]
    ]
    previous_params = parse_qs(urlsplit(second_body["previous"]).query)
    assert "cursor" in previous_params
    assert {
        key: value for key, value in previous_params.items() if key != "cursor"
    } == {name: [value] for name, value in params.items()}
    assert api_client.get(second_body["previous"]).json() == first_body
    third = api_client.get(second_body["next"])
    assert third.status_code == 200
    assert third.json()["next"] is None
    assert [row["id"] for row in third.json()["results"]] == [
        coin.pk for coin in coins[20:]
    ]


def test_filterset_applies_validated_bounds_once(
    api_url, api_client, history, monkeypatch
):
    original = CoinPriceFilterSet.filter_queryset
    calls = []

    def filter_queryset(self, queryset):
        calls.append(self.form.cleaned_data.copy())
        return original(self, queryset)

    monkeypatch.setattr(CoinPriceFilterSet, "filter_queryset", filter_queryset)

    response = api_client.get(
        api_url("coin-history-list"),
        {"symbol": "BTC", "min_price": "0", "max_price": "100"},
    )

    assert response.status_code == 200
    assert [row["id"] for row in response.json()["results"]] == [
        history[0].pk,
        history[3].pk,
    ]
    assert len(calls) == 1
    assert calls[0]["min_price"] == 0.0
    assert calls[0]["max_price"] == 100.0


def test_filterset_is_lazy_and_keeps_loaded_snapshot(
    history, django_assert_num_queries
):
    with django_assert_num_queries(0):
        filters = CoinPriceFilterSet(
            queryset=CoinPrice.objects.select_related("snapshot").order_by(
                "snapshot__created_at", "snapshot_id", "id"
            ),
            data={"min_price": "100", "max_price": "100"},
        )
        assert filters.is_valid()
        queryset = filters.qs
    with django_assert_num_queries(1):
        assert [(coin.pk, coin.snapshot.created_at) for coin in queryset] == [
            (history[index].pk, history[index].snapshot.created_at) for index in [2, 3]
        ]


@pytest.mark.parametrize(
    "query, field, message",
    [
        ("min_price=NaN", "min_price", "Введите конечное число."),
        (
            "min_price=1&min_price=2",
            "min_price",
            "Параметр должен быть передан только один раз.",
        ),
        (
            "min_price=100&max_price=99",
            "max_price",
            "Значение max_price должно быть не меньше min_price.",
        ),
    ],
)
def test_filterset_retains_validation_errors_on_repeated_checks(
    query, field, message, django_assert_num_queries
):
    filters = CoinPriceFilterSet(
        data=QueryDict(query), queryset=CoinPrice.objects.all()
    )
    with django_assert_num_queries(0):
        assert not filters.is_valid()
        assert not filters.is_valid()
        assert filters.errors == {field: [message]}
        assert filters.errors.as_data()[field][0].code == "invalid"


@pytest.mark.parametrize("coin_count", [0, 1, 10, 20, 100])
@pytest.mark.parametrize("symbol", [None, "bTc"])
@pytest.mark.parametrize("response_format", ["json", "api"])
def test_filtered_history_query_budget(
    api_url,
    api_client,
    coin_factory,
    coin_count,
    symbol,
    response_format,
    django_assert_num_queries,
):
    excluded = Snapshot.objects.create(created_at=TIMESTAMP - timedelta(days=1))
    coin_factory(excluded, price=50.0)
    coins = []
    for index in range(coin_count):
        snapshot = Snapshot.objects.create(
            created_at=TIMESTAMP + timedelta(minutes=index)
        )
        coins.append(coin_factory(snapshot))
    params = {"min_price": "100", "max_price": "200", "format": response_format}
    if symbol is not None:
        params["symbol"] = symbol

    # Курсор получает страницу и маркер продолжения одним SELECT без COUNT.
    with django_assert_num_queries(1) as queries:
        response = api_client.get(api_url("coin-history-list"), params)
        assert response.status_code == 200
        assert response.is_rendered
        assert response.content
        body = response.json() if response_format == "json" else response.data

    assert "count" not in body
    assert [row["id"] for row in body["results"]] == [coin.pk for coin in coins[:10]]
    assert [row["created_at"] for row in body["results"]] == [
        (TIMESTAMP + timedelta(minutes=index)).isoformat().replace("+00:00", "Z")
        for index in range(min(coin_count, 10))
    ]
    if coin_count:
        assert "JOIN" in queries.captured_queries[-1]["sql"].upper()
    if response_format == "api":
        assert response["Content-Type"].startswith("text/html")
        assert b"<html" in response.content


def test_filtered_full_history_query_budget(
    api_url, api_client, coin_factory, django_assert_num_queries, django_user_model
):
    api_client.force_authenticate(
        django_user_model.objects.create_user(username="reader")
    )
    coins = []
    for index in range(100):
        snapshot = Snapshot.objects.create(
            created_at=TIMESTAMP + timedelta(minutes=index)
        )
        coins.append(coin_factory(snapshot))
    url = api_url("coin-history-list") + "?symbol=BTC&min_price=100&max_price=200"
    returned: list[int] = []

    with django_assert_num_queries(10):
        for _ in range(10):
            assert url is not None
            response = api_client.get(url)
            assert response.status_code == 200
            body = response.json()
            returned.extend(row["id"] for row in body["results"])
            url = body["next"]

    assert url is None
    assert returned == [coin.pk for coin in coins]
