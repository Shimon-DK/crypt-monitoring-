from datetime import datetime, timezone
from typing import Protocol, cast

import pytest
from django.db.models import Manager

from crypto.models import CoinPrice, Snapshot
from crypto.serializers import (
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
    snapshot, coin_price_factory, symbol
):
    coin = coin_price_factory(snapshot, symbol=symbol)

    assert CoinPriceSerializer(coin).data == {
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
    snapshot, coin_price_factory
):
    first = coin_price_factory(snapshot, symbol="bTc")
    second = coin_price_factory(snapshot, name="Ethereum", symbol="ETH", price=80.0)
    other_snapshot = Snapshot.objects.create()
    coin_price_factory(other_snapshot, symbol="BTC", price=999.0)

    data = SnapshotDetailSerializer(snapshot).data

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
