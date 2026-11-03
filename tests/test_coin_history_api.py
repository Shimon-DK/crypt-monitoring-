from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from rest_framework.test import APIClient

from crypto.models import CoinPrice, Snapshot
from crypto.serializers import CoinHistorySerializer

pytestmark = pytest.mark.django_db


@pytest.fixture
def api_client():
    return APIClient()


@pytest.fixture
def snapshot():
    return Snapshot.objects.create(created_at=datetime(2026, 10, 6, 12, 0, tzinfo=UTC))


def create_coin(snapshot, **overrides):
    values = {
        "name": "Bitcoin",
        "symbol": "bTc",
        "price": 100.5,
        "change_24h": -2.5,
        "total_volume": 1_000.0,
        "market_cap": 10_000.0,
    }
    values.update(overrides)
    return CoinPrice.objects.create(snapshot=snapshot, **values)


@pytest.fixture
def mixed_history(snapshot):
    later = Snapshot.objects.create(created_at=snapshot.created_at + timedelta(days=1))
    earlier = Snapshot.objects.create(
        created_at=snapshot.created_at - timedelta(days=1)
    )
    latest_coin = create_coin(later, symbol="BTC")
    middle_coin = create_coin(snapshot, symbol="btc")
    earliest_coin = create_coin(earlier, symbol="bTc")
    ether = create_coin(earlier, name="Ethereum", symbol="ETH")
    wrapped = create_coin(snapshot, name="Wrapped Bitcoin", symbol="WBTC")
    return [earliest_coin, ether, middle_coin, wrapped, latest_coin]


def test_empty_coin_history_is_paginated(api_url, api_client):
    response = api_client.get(api_url("coin-history-list"))

    assert response.status_code == 200
    assert response.json() == {
        "next": None,
        "previous": None,
        "results": [],
    }


def test_coin_history_has_exact_fields_and_snapshot_timestamp(
    api_url, api_client, snapshot
):
    coin = create_coin(snapshot)

    response = api_client.get(api_url("coin-history-list"))

    assert response.status_code == 200
    assert set(response.json()) == {"next", "previous", "results"}
    assert response.json()["results"] == [
        {
            "id": coin.pk,
            "snapshot": snapshot.pk,
            "created_at": "2026-10-06T12:00:00Z",
            "name": "Bitcoin",
            "symbol": "bTc",
            "price": 100.5,
            "change_24h": -2.5,
            "total_volume": 1_000.0,
            "market_cap": 10_000.0,
        }
    ]


def test_history_timestamp_is_read_only(snapshot):
    coin = create_coin(snapshot)
    serializer = CoinHistorySerializer(
        coin, data={"created_at": "2000-01-01T00:00:00Z"}, partial=True
    )

    assert serializer.fields["created_at"].read_only
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data == {}
    serializer.save()
    snapshot.refresh_from_db()
    assert snapshot.created_at == datetime(2026, 10, 6, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize("symbol", ["BTC", "btc", "bTc"])
def test_symbol_filter_is_case_insensitive_and_exact(
    api_url, api_client, mixed_history, symbol
):
    response = api_client.get(api_url("coin-history-list"), {"symbol": symbol})

    assert response.status_code == 200
    body = response.json()
    assert "count" not in body
    assert [row["id"] for row in body["results"]] == [
        coin.pk for coin in mixed_history if coin.symbol.lower() == "btc"
    ]
    assert [row["symbol"] for row in body["results"]] == ["bTc", "btc", "BTC"]
    assert len({row["snapshot"] for row in body["results"]}) == 3


def test_unknown_symbol_returns_empty_history(api_url, api_client, mixed_history):
    response = api_client.get(api_url("coin-history-list"), {"symbol": "UNKNOWN"})

    assert response.status_code == 200
    assert response.json() == {
        "next": None,
        "previous": None,
        "results": [],
    }


@pytest.mark.parametrize("params", [{}, {"symbol": ""}])
def test_absent_or_empty_symbol_returns_all_history(
    api_url, api_client, mixed_history, params
):
    response = api_client.get(api_url("coin-history-list"), params)

    assert response.status_code == 200
    assert "count" not in response.json()
    assert [row["id"] for row in response.json()["results"]] == [
        coin.pk for coin in mixed_history
    ]


def test_history_order_uses_timestamp_then_snapshot_id_then_coin_id(
    api_url, api_client, snapshot
):
    tied_snapshot = Snapshot.objects.create(created_at=snapshot.created_at)
    earlier = Snapshot.objects.create(
        created_at=snapshot.created_at - timedelta(days=1)
    )
    later = Snapshot.objects.create(created_at=snapshot.created_at + timedelta(days=1))
    later_coin = create_coin(later)
    tied_coin = create_coin(tied_snapshot)
    first_coin = create_coin(snapshot, symbol="ZZZ")
    second_coin = create_coin(snapshot, symbol="AAA")
    earlier_coin = create_coin(earlier)

    response = api_client.get(api_url("coin-history-list"))

    assert response.status_code == 200
    assert [row["id"] for row in response.json()["results"]] == [
        earlier_coin.pk,
        first_coin.pk,
        second_coin.pk,
        tied_coin.pk,
        later_coin.pk,
    ]


@pytest.mark.parametrize("symbol", [None, "bTc"])
def test_history_cursor_pagination_filters_first_and_keeps_symbol(
    api_url, api_client, snapshot, symbol
):
    coins = []
    for index in range(25):
        current = Snapshot.objects.create(
            created_at=snapshot.created_at + timedelta(minutes=index)
        )
        # Distractors precede BTC so pagination before filtering would lose rows.
        if index < 5:
            coins.append(create_coin(current, name="Ethereum", symbol="ETH"))
        coins.append(create_coin(current, symbol=("BTC", "btc", "bTc")[index % 3]))
    expected = [
        coin for coin in coins if symbol is None or coin.symbol.lower() == "btc"
    ]
    params = {} if symbol is None else {"symbol": symbol}

    first = api_client.get(api_url("coin-history-list"), params)

    assert first.status_code == 200
    first_body = first.json()
    assert "count" not in first_body
    assert first_body["previous"] is None
    assert [row["id"] for row in first_body["results"]] == [
        coin.pk for coin in expected[:10]
    ]
    next_params = parse_qs(urlsplit(first_body["next"]).query)
    assert "cursor" in next_params and "page" not in next_params
    if symbol is not None:
        assert next_params["symbol"] == [symbol]

    second = api_client.get(first_body["next"])

    assert second.status_code == 200
    second_body = second.json()
    assert "count" not in second_body
    assert second_body["next"] is not None
    assert [row["id"] for row in second_body["results"]] == [
        coin.pk for coin in expected[10:20]
    ]
    third = api_client.get(second_body["next"])
    assert third.status_code == 200
    assert third.json()["next"] is None
    assert [row["id"] for row in third.json()["results"]] == [
        coin.pk for coin in expected[20:]
    ]
    previous_params = parse_qs(urlsplit(second_body["previous"]).query)
    if symbol is not None:
        assert previous_params["symbol"] == [symbol]
    previous = api_client.get(second_body["previous"])
    assert previous.status_code == 200
    assert previous.json() == first_body


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_coin_history_rejects_writes_without_changing_database(
    api_url, api_client, snapshot, method
):
    coin = create_coin(snapshot)
    before_snapshots = list(Snapshot.objects.order_by("pk").values())
    before_prices = list(CoinPrice.objects.order_by("pk").values())

    response = getattr(api_client, method)(
        api_url("coin-history-list"),
        {"id": coin.pk, "snapshot": snapshot.pk, "symbol": "ETH", "price": 0},
        format="json",
    )

    assert response.status_code == 405
    assert list(Snapshot.objects.order_by("pk").values()) == before_snapshots
    assert list(CoinPrice.objects.order_by("pk").values()) == before_prices


def test_coin_history_has_no_detail_route(api_client, snapshot):
    coin = create_coin(snapshot)

    response = api_client.get(f"/api/v1/coins/{coin.pk}/")

    assert response.status_code == 404


@pytest.mark.parametrize("method", ["head", "options"])
def test_coin_history_supports_head_and_options(api_url, api_client, method):
    response = getattr(api_client, method)(api_url("coin-history-list"))

    assert response.status_code == 200
    assert set(response["Allow"].split(", ")) == {"GET", "HEAD", "OPTIONS"}


def test_coin_history_browsable_api_renders(api_url, api_client, snapshot):
    create_coin(snapshot)

    response = api_client.get(api_url("coin-history-list"), HTTP_ACCEPT="text/html")

    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/html")
    assert b"<html" in response.content


@pytest.mark.parametrize("coin_count", [1, 10, 20])
@pytest.mark.parametrize("symbol", [None, "BTC"])
def test_history_reads_snapshot_timestamps_without_n_plus_one(
    api_url, api_client, snapshot, django_assert_num_queries, coin_count, symbol
):
    coins = []
    for index in range(coin_count):
        current = Snapshot.objects.create(
            created_at=snapshot.created_at + timedelta(minutes=index)
        )
        coins.append(create_coin(current))

    with django_assert_num_queries(1):
        response = api_client.get(
            api_url("coin-history-list"), {"symbol": symbol} if symbol else {}
        )
        assert response.status_code == 200
        data = response.json()
        assert "count" not in data
        assert (data["next"] is not None) == (coin_count > 10)
        assert data["previous"] is None
        assert len(data["results"]) == min(coin_count, 10)
        assert [row["id"] for row in data["results"]] == [
            coin.pk for coin in coins[:10]
        ]
        assert [row["snapshot"] for row in data["results"]] == [
            coin.snapshot_id for coin in coins[:10]
        ]
        assert [row["created_at"] for row in data["results"]] == [
            coin.snapshot.created_at.isoformat().replace("+00:00", "Z")
            for coin in coins[:10]
        ]
