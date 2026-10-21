from datetime import datetime, timedelta, timezone
from typing import Protocol, cast

import pytest
from django.db.models import Manager

from crypto.models import CoinPrice, Snapshot
from crypto.serializers import (
    CoinHistorySerializer,
    CoinPriceSerializer,
    SnapshotDetailSerializer,
    SnapshotListSerializer,
)

pytestmark = pytest.mark.django_db


class SnapshotWithPrices(Protocol):
    prices: Manager[CoinPrice]


@pytest.fixture
def snapshot():
    return Snapshot.objects.create(
        created_at=datetime(2026, 10, 6, 12, 0, tzinfo=timezone.utc)
    )


@pytest.fixture
def coin_price_factory():
    def create_coin(snapshot_obj, **overrides):
        values = {
            "name": "Bitcoin",
            "symbol": "BTC",
            "price": 100.5,
            "change_24h": -2.5,
            "total_volume": 1_000.0,
            "market_cap": 10_000.0,
        }
        values.update(overrides)
        return CoinPrice.objects.create(snapshot=snapshot_obj, **values)

    return create_coin


@pytest.mark.parametrize("symbol", ["BTC", "btc", "bTc"])
def test_coin_price_serializer_returns_exact_fields_and_preserves_case(
    snapshot, coin_price_factory, symbol, django_assert_num_queries
):
    coin = coin_price_factory(snapshot, symbol=symbol)

    with django_assert_num_queries(0):
        data = CoinPriceSerializer(coin).data

    assert data == {
        "id": coin.pk,
        "name": "Bitcoin",
        "symbol": symbol,
        "price": 100.5,
        "change_24h": -2.5,
        "total_volume": 1_000.0,
        "market_cap": 10_000.0,
    }


def test_snapshot_list_serializer_returns_only_id_and_timestamp(
    snapshot, coin_price_factory, django_assert_num_queries
):
    coin_price_factory(snapshot)

    with django_assert_num_queries(0):
        data = SnapshotListSerializer(snapshot).data

    assert data == {"id": snapshot.pk, "created_at": "2026-10-06T12:00:00Z"}


def test_snapshot_detail_serializer_nests_only_its_related_prices(
    snapshot, coin_price_factory, django_assert_num_queries
):
    first = coin_price_factory(snapshot, symbol="bTc")
    second = coin_price_factory(snapshot, name="Ethereum", symbol="ETH", price=80.0)
    other_snapshot = Snapshot.objects.create()
    coin_price_factory(other_snapshot, symbol="BTC", price=999.0)

    loaded_snapshot = Snapshot.objects.prefetch_related("prices").get(pk=snapshot.pk)

    with django_assert_num_queries(0):
        data = SnapshotDetailSerializer(loaded_snapshot).data
        assert SnapshotDetailSerializer(loaded_snapshot).data == data

    assert set(data) == {"id", "created_at", "prices"}
    assert data["id"] == snapshot.pk
    assert data["created_at"] == "2026-10-06T12:00:00Z"
    prices_by_id = {price["id"]: price for price in data["prices"]}
    assert len(data["prices"]) == 2
    assert prices_by_id == {
        first.pk: {
            "id": first.pk,
            "name": "Bitcoin",
            "symbol": "bTc",
            "price": 100.5,
            "change_24h": -2.5,
            "total_volume": 1_000.0,
            "market_cap": 10_000.0,
        },
        second.pk: {
            "id": second.pk,
            "name": "Ethereum",
            "symbol": "ETH",
            "price": 80.0,
            "change_24h": -2.5,
            "total_volume": 1_000.0,
            "market_cap": 10_000.0,
        },
    }


@pytest.mark.parametrize("coin_count", [1, 10, 20])
def test_history_serializer_uses_loaded_snapshot_without_queries(
    snapshot, coin_price_factory, django_assert_num_queries, coin_count
):
    coins = [
        coin_price_factory(
            Snapshot.objects.create(
                created_at=snapshot.created_at + timedelta(minutes=index)
            )
        )
        for index in range(coin_count)
    ]
    loaded_coins = list(
        CoinPrice.objects.filter(pk__in=[coin.pk for coin in coins])
        .select_related("snapshot")
        .order_by("id")
    )

    with django_assert_num_queries(0):
        data = CoinHistorySerializer(loaded_coins, many=True).data
        assert CoinHistorySerializer(loaded_coins, many=True).data == data

    assert len(data) == coin_count
    assert [row["id"] for row in data] == [coin.pk for coin in coins]
    assert [row["snapshot"] for row in data] == [coin.snapshot_id for coin in coins]
    assert [row["created_at"] for row in data] == [
        coin.snapshot.created_at.isoformat().replace("+00:00", "Z")
        for coin in coins
    ]


def test_empty_snapshot_detail_returns_empty_prices(snapshot):
    assert SnapshotDetailSerializer(snapshot).data == {
        "id": snapshot.pk,
        "created_at": "2026-10-06T12:00:00Z",
        "prices": [],
    }


def test_nested_prices_are_read_only_and_cannot_change_related_rows(
    snapshot, coin_price_factory
):
    coin = coin_price_factory(snapshot)
    serializer = cast(
        SnapshotDetailSerializer,
        SnapshotDetailSerializer(
            snapshot,
            data={"prices": [{"id": coin.pk, "symbol": "ETH", "price": -1.0}]},
            partial=True,
        ),
    )

    assert serializer.fields["prices"].read_only is True
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data == {}
    serializer.save()

    coin.refresh_from_db()
    assert coin.symbol == "BTC"
    assert coin.price == 100.5
    assert cast(SnapshotWithPrices, snapshot).prices.count() == 1
