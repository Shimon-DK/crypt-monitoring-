from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from django.db import connection
from django.urls import reverse
from rest_framework.test import APIClient

from crypto import services
from crypto.models import CoinPrice, Snapshot
from crypto.serializers import CoinPriceSerializer

pytestmark = pytest.mark.django_db

URL = "/api/v1/analytics/top-movers/"
TIMESTAMP = datetime(2026, 10, 9, 12, 0, tzinfo=UTC)
COIN_FIELDS = {
    "id",
    "name",
    "symbol",
    "price",
    "change_24h",
    "total_volume",
    "market_cap",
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
    def create_coin(snapshot, *, symbol="BTC", change_24h=5.0):
        return CoinPrice.objects.create(
            snapshot=snapshot,
            name=symbol,
            symbol=symbol,
            price=10.5,
            change_24h=change_24h,
            total_volume=100.0,
            market_cap=1000.0,
        )

    return create_coin


def test_top_movers_without_snapshots(api_url, api_client):
    response = api_client.get(api_url("top-movers"))

    assert response.status_code == 200
    assert response.json() == []


def test_empty_latest_snapshot_does_not_fall_back(api_url, api_client, coin_factory):
    older = Snapshot.objects.create(created_at=TIMESTAMP - timedelta(days=1))
    coin_factory(older, change_24h=999.0)
    Snapshot.objects.create(created_at=TIMESTAMP)

    response = api_client.get(api_url("top-movers"))

    assert response.status_code == 200
    assert response.json() == []


def test_top_movers_signed_order_and_exact_fields(api_url, api_client, coin_factory):
    snapshot = Snapshot.objects.create(created_at=TIMESTAMP)
    changes = [-30.0, 0.0, 5.0, -1.0, 12.0]
    coins = [
        coin_factory(snapshot, symbol=f"COIN{index}", change_24h=change)
        for index, change in enumerate(changes)
    ]

    response = api_client.get(api_url("top-movers"))

    assert response.status_code == 200
    assert response.json() == [
        {
            "id": coins[index].pk,
            "name": f"COIN{index}",
            "symbol": f"COIN{index}",
            "price": 10.5,
            "change_24h": changes[index],
            "total_volume": 100.0,
            "market_cap": 1000.0,
        }
        for index in [4, 2, 1, 3, 0]
    ]


def test_top_movers_ties_at_limit_use_id_not_symbol(api_url, api_client, coin_factory):
    snapshot = Snapshot.objects.create(created_at=TIMESTAMP)
    coins = [
        coin_factory(snapshot, symbol=f"COIN{15 - index:02}", change_24h=0.0)
        for index in range(15)
    ]

    response = api_client.get(api_url("top-movers"))

    assert response.status_code == 200
    assert [row["id"] for row in response.json()] == [coin.pk for coin in coins[:10]]


def test_top_movers_uses_timestamp_before_id(api_url, api_client, coin_factory):
    latest = Snapshot.objects.create(created_at=TIMESTAMP)
    latest_coin = coin_factory(latest, change_24h=-10.0)
    older_with_larger_id = Snapshot.objects.create(
        created_at=TIMESTAMP - timedelta(days=1)
    )
    coin_factory(older_with_larger_id, change_24h=999.0)

    response = api_client.get(api_url("top-movers"))

    assert response.status_code == 200
    assert [row["id"] for row in response.json()] == [latest_coin.pk]


def test_top_movers_breaks_snapshot_timestamp_ties_by_id(
    api_url, api_client, coin_factory
):
    older = Snapshot.objects.create(created_at=TIMESTAMP)
    coin_factory(older, change_24h=999.0)
    latest = Snapshot.objects.create(created_at=TIMESTAMP)
    latest_coin = coin_factory(latest, change_24h=-10.0)

    response = api_client.get(api_url("top-movers"))

    assert response.status_code == 200
    assert [row["id"] for row in response.json()] == [latest_coin.pk]


@pytest.mark.parametrize("method", ["head", "options"])
def test_top_movers_head_and_options(api_url, api_client, coin_factory, method):
    snapshot = Snapshot.objects.create(created_at=TIMESTAMP)
    coin_factory(snapshot)

    response = getattr(api_client, method)(api_url("top-movers"))

    assert response.status_code == 200
    assert set(response["Allow"].split(", ")) == {"GET", "HEAD", "OPTIONS"}
    if method == "head":
        assert response.content == b""
    else:
        assert "actions" not in response.json()


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_top_movers_rejects_writes(api_url, api_client, coin_factory, method):
    snapshot = Snapshot.objects.create(created_at=TIMESTAMP)
    coin_factory(snapshot)
    before = list(CoinPrice.objects.values())

    response = getattr(api_client, method)(
        api_url("top-movers"), {"change_24h": 999.0}, format="json"
    )

    assert response.status_code == 405
    assert list(CoinPrice.objects.values()) == before
    assert list(Snapshot.objects.values_list("id", flat=True)) == [snapshot.pk]


def test_top_movers_view_delegates_to_service(
    api_url, api_client, coin_factory, monkeypatch
):
    snapshot = Snapshot.objects.create(created_at=TIMESTAMP)
    coin = coin_factory(snapshot)
    get_coins = Mock(return_value=[coin])
    monkeypatch.setattr(services, "list_top_movers", get_coins)

    response = api_client.get(api_url("top-movers"))

    assert response.status_code == 200
    assert [row["id"] for row in response.json()] == [coin.pk]
    get_coins.assert_called_once_with(snapshot_id=snapshot.pk)
    assert reverse("top-movers", kwargs={"version": "v1"}) == URL


def test_loaded_top_movers_serialize_without_queries(
    coin_factory, django_assert_num_queries
):
    snapshot = Snapshot.objects.create(created_at=TIMESTAMP)
    for index in range(15):
        coin_factory(snapshot, symbol=f"COIN{index}", change_24h=float(index))
    coins = list(services.list_top_movers())

    with django_assert_num_queries(0):
        data = CoinPriceSerializer(coins, many=True).data
        assert len(data) == 10
        assert data[0]["change_24h"] == 14.0


@pytest.mark.parametrize("coin_count", [None, 0, 1, 5, 10, 15, 100])
@pytest.mark.parametrize("response_format", ["json", "api"])
def test_top_movers_query_budget(
    api_url,
    api_client,
    coin_factory,
    coin_count,
    response_format,
    django_assert_num_queries,
):
    coins = []
    if coin_count is not None:
        snapshot = Snapshot.objects.create(created_at=TIMESTAMP)
        coins = [
            coin_factory(snapshot, symbol=f"COIN{index}", change_24h=float(index))
            for index in range(coin_count)
        ]

    # Miss собирает весь набор за четыре SQL независимо от числа монет.
    expected_queries = 1 if coin_count is None else 4
    with django_assert_num_queries(expected_queries) as queries:
        response = api_client.get(api_url("top-movers"), {"format": response_format})
        assert response.status_code == 200
        assert response.is_rendered
        assert response.content
        body = response.json() if response_format == "json" else response.data

    assert isinstance(body, list)
    assert [row["id"] for row in body] == [coin.pk for coin in coins[-10:][::-1]]
    assert all(set(row) == COIN_FIELDS for row in body)
    if response_format == "api":
        assert response["Content-Type"].startswith("text/html")
        assert b"<html" in response.content
    if coin_count is not None:
        price_sql = next(
            query["sql"].upper()
            for query in queries.captured_queries
            if '"CHANGE_24H" DESC' in query["sql"].upper()
        )
        assert (
            'ORDER BY "CRYPTO_COINPRICE"."CHANGE_24H" DESC, "CRYPTO_COINPRICE"."ID" ASC'
            in price_sql
        )
        assert "LIMIT 10" in price_sql
