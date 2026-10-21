from typing import Protocol, cast

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.models import CharField, Manager
from django.utils import timezone
from psycopg2 import errorcodes

from crypto.models import CoinPrice, Snapshot

pytestmark = pytest.mark.django_db


class SnapshotWithPrices(Protocol):
    prices: Manager[CoinPrice]


class CoinPriceWithSnapshotId(Protocol):
    snapshot_id: int


def snapshot_prices(snapshot: Snapshot) -> Manager[CoinPrice]:
    return cast(SnapshotWithPrices, snapshot).prices


@pytest.fixture(autouse=True)
def require_postgresql():
    assert connection.vendor == "postgresql"


def coin_values(snapshot_obj, **overrides):
    values = {
        "snapshot": snapshot_obj,
        "name": "Bitcoin",
        "symbol": "BTC",
        "price": 100.5,
        "change_24h": -2.5,
        "total_volume": 1_000.0,
        "market_cap": 10_000.0,
    }
    values.update(overrides)
    return values


@pytest.mark.parametrize("snapshot_id", [1, 42])
def test_snapshot_str_includes_id(snapshot_id):
    snapshot = Snapshot(id=snapshot_id)

    assert str(snapshot) == f"Snapshot {snapshot_id}"


@pytest.mark.parametrize("symbol", ["BTC", "ETH", "bTc"])
def test_coin_price_str_returns_symbol(symbol):
    coin = CoinPrice(name="Bitcoin", symbol=symbol)

    assert str(coin) == symbol


@pytest.mark.parametrize(
    ("field_name", "expected_max_length"),
    [("name", 100), ("symbol", 20)],
)
def test_coin_price_text_field_max_length(field_name, expected_max_length):
    field = CoinPrice._meta.get_field(field_name)
    assert isinstance(field, CharField)
    assert field.max_length == expected_max_length


def test_snapshot_created_at_is_timezone_aware():
    before = timezone.now()
    snapshot = Snapshot.objects.create()
    after = timezone.now()
    snapshot.refresh_from_db()

    assert timezone.is_aware(snapshot.created_at)
    assert before <= snapshot.created_at <= after


def test_coin_price_round_trip_and_reverse_relation():
    snapshot = Snapshot.objects.create()
    coin = CoinPrice.objects.create(**coin_values(snapshot, symbol="bTc"))
    saved = snapshot_prices(snapshot).get()

    assert saved.pk == coin.pk
    assert cast(CoinPriceWithSnapshotId, saved).snapshot_id == snapshot.pk
    assert saved.name == "Bitcoin"
    assert saved.symbol == "bTc"
    assert saved.price == 100.5
    assert saved.change_24h == -2.5
    assert saved.total_volume == 1_000.0
    assert saved.market_cap == 10_000.0


def test_deleting_snapshot_cascades_only_its_own_prices():
    deleted_snapshot = Snapshot.objects.create()
    retained_snapshot = Snapshot.objects.create()
    deleted_price = CoinPrice.objects.create(**coin_values(deleted_snapshot))
    retained_price = CoinPrice.objects.create(**coin_values(retained_snapshot))

    deleted_snapshot.delete()

    assert not CoinPrice.objects.filter(pk=deleted_price.pk).exists()
    assert CoinPrice.objects.filter(pk=retained_price.pk).exists()
    assert snapshot_prices(retained_snapshot).count() == 1


@pytest.mark.parametrize("duplicate_symbol", ["BTC", "btc"])
def test_symbol_is_unique_case_insensitively_within_snapshot(duplicate_symbol):
    snapshot = Snapshot.objects.create()
    CoinPrice.objects.create(**coin_values(snapshot))

    with pytest.raises(IntegrityError) as error, transaction.atomic():
        CoinPrice.objects.create(**coin_values(snapshot, symbol=duplicate_symbol))

    cause = error.value.__cause__
    assert cause is not None
    assert getattr(cause, "pgcode", None) == errorcodes.UNIQUE_VIOLATION
    assert (
        getattr(getattr(cause, "diag", None), "constraint_name", None)
        == "crypto_coinprice_snapshot_symbol_ci_uniq"
    )
    assert snapshot_prices(snapshot).count() == 1


@pytest.mark.parametrize("other_symbol", ["BTC", "btc"])
def test_symbol_can_repeat_in_another_snapshot_with_original_case(other_symbol):
    first_snapshot = Snapshot.objects.create()
    other_snapshot = Snapshot.objects.create()
    CoinPrice.objects.create(**coin_values(first_snapshot))

    other_price = CoinPrice.objects.create(
        **coin_values(other_snapshot, symbol=other_symbol)
    )
    other_price.refresh_from_db()

    assert other_price.symbol == other_symbol
    assert snapshot_prices(first_snapshot).count() == 1
    assert snapshot_prices(other_snapshot).count() == 1


@pytest.mark.parametrize("field", ["price", "total_volume", "market_cap"])
def test_negative_numeric_value_is_rejected_by_database(field):
    snapshot = Snapshot.objects.create()

    with pytest.raises(IntegrityError) as error, transaction.atomic():
        CoinPrice.objects.create(**coin_values(snapshot, **{field: -0.01}))

    cause = error.value.__cause__
    assert cause is not None
    assert getattr(cause, "pgcode", None) == errorcodes.CHECK_VIOLATION
    assert (
        getattr(getattr(cause, "diag", None), "constraint_name", None)
        == f"crypto_coinprice_{field}_nonnegative"
    )


@pytest.mark.parametrize(
    "field",
    ["snapshot", "name", "symbol", "price", "change_24h", "total_volume", "market_cap"],
)
def test_required_field_rejects_null_at_database_level(field):
    snapshot = Snapshot.objects.create()

    with pytest.raises(IntegrityError) as error, transaction.atomic():
        CoinPrice.objects.create(**coin_values(snapshot, **{field: None}))

    cause = error.value.__cause__
    assert cause is not None
    assert getattr(cause, "pgcode", None) == errorcodes.NOT_NULL_VIOLATION


def test_zero_values_and_negative_daily_change_are_allowed():
    snapshot = Snapshot.objects.create()
    coin = CoinPrice.objects.create(
        **coin_values(
            snapshot,
            price=0,
            total_volume=0,
            market_cap=0,
            change_24h=-12.5,
        )
    )
    coin.refresh_from_db()

    assert coin.price == 0
    assert coin.total_volume == 0
    assert coin.market_cap == 0
    assert coin.change_24h == -12.5


@pytest.mark.django_db(transaction=True)
def test_nonexistent_snapshot_id_is_rejected_by_database():
    values = coin_values(None)
    values.pop("snapshot")
    values["snapshot_id"] = 2_147_483_647

    with pytest.raises(IntegrityError) as error:
        CoinPrice.objects.create(**values)

    cause = error.value.__cause__
    assert cause is not None
    assert getattr(cause, "pgcode", None) == errorcodes.FOREIGN_KEY_VIOLATION
