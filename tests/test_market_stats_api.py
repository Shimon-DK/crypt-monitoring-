from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from django.db import connection
from django.urls import reverse
from rest_framework.test import APIClient

from crypto import services
from crypto.models import CoinPrice, Snapshot
from crypto.serializers import MarketStatsSerializer

pytestmark = pytest.mark.django_db

URL = "/api/v1/analytics/market-stats/"
TIMESTAMP = datetime(2026, 10, 9, 12, 0, tzinfo=UTC)
EMPTY_STATS: services.MarketStats = {
    "min_price": None,
    "max_price": None,
    "avg_price": None,
    "total_market_cap": None,
}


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
    def create_coin(snapshot, *, price=10.0, market_cap=100.0, symbol="BTC"):
        return CoinPrice.objects.create(
            snapshot=snapshot,
            name=symbol,
            symbol=symbol,
            price=price,
            change_24h=-2.5,
            total_volume=0.0,
            market_cap=market_cap,
        )

    return create_coin


def test_market_stats_without_snapshots(api_url, api_client):
    response = api_client.get(api_url("market-stats"))

    assert response.status_code == 200
    assert response.json() == EMPTY_STATS


def test_empty_latest_snapshot_does_not_fall_back(api_url, api_client, coin_factory):
    older = Snapshot.objects.create(created_at=TIMESTAMP - timedelta(days=1))
    coin_factory(older, price=999.0, market_cap=999.0)
    Snapshot.objects.create(created_at=TIMESTAMP)

    response = api_client.get(api_url("market-stats"))

    assert response.status_code == 200
    assert response.json() == EMPTY_STATS


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        (
            [(12.5, 125.0)],
            {
                "min_price": 12.5,
                "max_price": 12.5,
                "avg_price": 12.5,
                "total_market_cap": 125.0,
            },
        ),
        (
            [(10.0, 100.0), (20.0, 200.0), (30.0, 300.0)],
            {
                "min_price": 10.0,
                "max_price": 30.0,
                "avg_price": 20.0,
                "total_market_cap": 600.0,
            },
        ),
        (
            [(0.0, 0.0), (10.0, 100.0), (20.0, 200.0)],
            {
                "min_price": 0.0,
                "max_price": 20.0,
                "avg_price": 10.0,
                "total_market_cap": 300.0,
            },
        ),
        (
            [(0.0, 0.0)],
            {
                "min_price": 0.0,
                "max_price": 0.0,
                "avg_price": 0.0,
                "total_market_cap": 0.0,
            },
        ),
        (
            [(1.0, 2.0), (2.0, 3.0), (2.0, 5.0)],
            {
                "min_price": 1.0,
                "max_price": 2.0,
                "avg_price": 5.0 / 3.0,
                "total_market_cap": 10.0,
            },
        ),
    ],
)
def test_market_stats_aggregates(api_url, api_client, coin_factory, rows, expected):
    snapshot = Snapshot.objects.create(created_at=TIMESTAMP)
    for index, (price, market_cap) in enumerate(rows):
        coin_factory(
            snapshot, price=price, market_cap=market_cap, symbol=f"COIN{index}"
        )

    response = api_client.get(api_url("market-stats"))

    assert response.status_code == 200
    assert set(response.json()) == set(EMPTY_STATS)
    assert response.json() == pytest.approx(expected, rel=1e-12, abs=1e-12)


def test_market_stats_uses_timestamp_before_id(api_url, api_client, coin_factory):
    latest = Snapshot.objects.create(created_at=TIMESTAMP)
    coin_factory(latest, price=25.0, market_cap=250.0)
    older_with_larger_id = Snapshot.objects.create(
        created_at=TIMESTAMP - timedelta(days=1)
    )
    coin_factory(older_with_larger_id, price=999.0, market_cap=999.0)

    response = api_client.get(api_url("market-stats"))

    assert response.json() == {
        "min_price": 25.0,
        "max_price": 25.0,
        "avg_price": 25.0,
        "total_market_cap": 250.0,
    }


def test_market_stats_breaks_timestamp_ties_by_id(api_url, api_client, coin_factory):
    first = Snapshot.objects.create(created_at=TIMESTAMP)
    coin_factory(first, price=999.0, market_cap=999.0)
    second = Snapshot.objects.create(created_at=TIMESTAMP)
    coin_factory(second, price=5.0, market_cap=50.0)

    response = api_client.get(api_url("market-stats"))

    assert response.json() == {
        "min_price": 5.0,
        "max_price": 5.0,
        "avg_price": 5.0,
        "total_market_cap": 50.0,
    }


@pytest.mark.parametrize("method", ["head", "options"])
def test_market_stats_head_and_options(api_url, api_client, method):
    response = getattr(api_client, method)(api_url("market-stats"))

    assert response.status_code == 200
    assert set(response["Allow"].split(", ")) == {"GET", "HEAD", "OPTIONS"}
    if method == "head":
        assert response.content == b""
    else:
        assert "actions" not in response.json()


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_market_stats_rejects_writes(api_url, api_client, coin_factory, method):
    snapshot = Snapshot.objects.create(created_at=TIMESTAMP)
    coin = coin_factory(snapshot)
    before = list(CoinPrice.objects.values())

    response = getattr(api_client, method)(
        api_url("market-stats"), {"price": 999.0}, format="json"
    )

    assert response.status_code == 405
    assert list(CoinPrice.objects.values()) == before
    assert list(Snapshot.objects.values_list("id", flat=True)) == [snapshot.pk]
    assert CoinPrice.objects.get(pk=coin.pk).price == 10.0


@pytest.mark.parametrize("response_format", ["json", "api"])
def test_market_stats_public_rendering(
    api_url, api_client, coin_factory, response_format
):
    snapshot = Snapshot.objects.create(created_at=TIMESTAMP)
    coin_factory(snapshot)

    response = api_client.get(api_url("market-stats"), {"format": response_format})

    assert response.status_code == 200
    if response_format == "json":
        assert response["Content-Type"].startswith("application/json")
        assert response.json()["total_market_cap"] == 100.0
    else:
        assert response["Content-Type"].startswith("text/html")
        assert b"<html" in response.content
        assert b"total_market_cap" in response.content


def test_market_stats_view_delegates_to_service(api_url, api_client, monkeypatch):
    stats = {
        "min_price": 1.0,
        "max_price": 3.0,
        "avg_price": 2.0,
        "total_market_cap": 9.0,
    }
    get_stats = Mock(return_value=stats)
    monkeypatch.setattr(services, "get_market_stats", get_stats)

    response = api_client.get(api_url("market-stats"))

    assert response.status_code == 200
    assert response.json() == stats
    get_stats.assert_called_once_with(snapshot_id=None)
    assert reverse("market-stats", kwargs={"version": "v1"}) == URL


def test_market_stats_serializer_does_not_query(django_assert_num_queries):
    stats: services.MarketStats = {
        "min_price": 1.0,
        "max_price": 3.0,
        "avg_price": 2.0,
        "total_market_cap": 9.0,
    }

    with django_assert_num_queries(0):
        assert MarketStatsSerializer(stats).data == stats
        assert MarketStatsSerializer(EMPTY_STATS).data == EMPTY_STATS


@pytest.mark.parametrize("coin_count", [None, 0, 1, 10, 100])
def test_market_stats_query_budget(
    api_url, api_client, coin_factory, coin_count, django_assert_num_queries
):
    if coin_count is not None:
        snapshot = Snapshot.objects.create(created_at=TIMESTAMP)
        for index in range(coin_count):
            coin_factory(snapshot, symbol=f"COIN{index}")

    # Miss собирает весь набор: Snapshot, агрегаты и две выборки лидеров.
    expected_queries = 1 if coin_count is None else 4
    with django_assert_num_queries(expected_queries) as queries:
        response = api_client.get(api_url("market-stats"), {"format": "json"})
        assert response.status_code == 200
        body = response.json()

    assert body == (
        EMPTY_STATS
        if not coin_count
        else {
            "min_price": 10.0,
            "max_price": 10.0,
            "avg_price": 10.0,
            "total_market_cap": 100.0 * coin_count,
        }
    )
    if coin_count is not None:
        aggregate_sql = next(
            query["sql"].upper()
            for query in queries.captured_queries
            if "MIN(" in query["sql"].upper()
        )
        assert all(
            function in aggregate_sql for function in ("MIN(", "MAX(", "AVG(", "SUM(")
        )
