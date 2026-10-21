from typing import Protocol, cast

import pytest
from django.db import DataError, IntegrityError, connection, models, transaction
from psycopg2 import errorcodes

from crypto.models import SYMBOL_MAX_LENGTH, CoinPrice, Snapshot, WatchlistItem

pytestmark = pytest.mark.django_db


class WatchlistItemWithUserId(Protocol):
    user_id: int


@pytest.fixture(autouse=True)
def require_postgresql():
    assert connection.vendor == "postgresql"


@pytest.fixture
def user(django_user_model):
    return django_user_model.objects.create_user(username="user_a")


@pytest.fixture
def other_user(django_user_model):
    return django_user_model.objects.create_user(username="user_b")


def test_watchlist_item_creation_and_round_trip(user):
    item = WatchlistItem.objects.create(user=user, symbol="BTC")
    item.refresh_from_db()

    assert item.pk is not None
    assert item.symbol == "BTC"
    assert isinstance(WatchlistItem._meta.pk, models.BigAutoField)


def test_watchlist_item_belongs_to_configured_user(user, django_user_model):
    item = WatchlistItem.objects.create(user=user, symbol="BTC")
    item.refresh_from_db()

    assert cast(WatchlistItemWithUserId, item).user_id == user.pk
    assert item.user == user
    assert WatchlistItem._meta.get_field("user").related_model is django_user_model


def test_watchlist_items_reverse_relation_contains_only_own_items(user, other_user):
    first = WatchlistItem.objects.create(user=user, symbol="BTC")
    second = WatchlistItem.objects.create(user=user, symbol="ETH")
    other = WatchlistItem.objects.create(user=other_user, symbol="BTC")

    assert set(user.watchlist_items.values_list("pk", flat=True)) == {
        first.pk,
        second.pk,
    }
    assert list(other_user.watchlist_items.values_list("pk", flat=True)) == [other.pk]


def test_duplicate_user_and_symbol_is_rejected_by_database(user):
    original = WatchlistItem.objects.create(user=user, symbol="BTC")

    with pytest.raises(IntegrityError) as error, transaction.atomic():
        WatchlistItem.objects.create(user=user, symbol="BTC")

    cause = error.value.__cause__
    assert cause is not None
    assert getattr(cause, "pgcode", None) == errorcodes.UNIQUE_VIOLATION
    assert (
        getattr(getattr(cause, "diag", None), "constraint_name", None)
        == "crypto_watchlistitem_user_symbol_uniq"
    )
    assert list(user.watchlist_items.values_list("pk", flat=True)) == [original.pk]


def test_same_symbol_is_allowed_for_different_users(user, other_user):
    first = WatchlistItem.objects.create(user=user, symbol="BTC")
    second = WatchlistItem.objects.create(user=other_user, symbol="BTC")

    assert first.pk != second.pk
    assert WatchlistItem.objects.filter(symbol="BTC").count() == 2


def test_deleting_user_cascades_only_own_watchlist_items(user, other_user):
    first = WatchlistItem.objects.create(user=user, symbol="BTC")
    second = WatchlistItem.objects.create(user=user, symbol="ETH")
    retained = WatchlistItem.objects.create(user=other_user, symbol="BTC")

    user.delete()

    assert not WatchlistItem.objects.filter(pk__in=[first.pk, second.pk]).exists()
    assert WatchlistItem.objects.get(pk=retained.pk).user == other_user


def test_symbol_max_length_is_twenty_and_boundary_value_persists(user):
    symbol = "X" * 20
    item = WatchlistItem.objects.create(user=user, symbol=symbol)
    item.refresh_from_db()

    assert WatchlistItem._meta.get_field("symbol").max_length == 20
    assert SYMBOL_MAX_LENGTH == 20
    assert CoinPrice._meta.get_field("symbol").max_length == SYMBOL_MAX_LENGTH
    assert item.symbol == symbol


def test_overlong_symbol_is_rejected_by_postgresql(user):
    with pytest.raises(DataError) as error, transaction.atomic():
        WatchlistItem.objects.create(user=user, symbol="X" * 21)

    cause = error.value.__cause__
    assert cause is not None
    assert getattr(cause, "pgcode", None) == errorcodes.STRING_DATA_RIGHT_TRUNCATION
    assert not user.watchlist_items.exists()


def test_watchlist_item_has_only_id_user_and_symbol_fields():
    assert {field.name for field in WatchlistItem._meta.fields} == {
        "id",
        "user",
        "symbol",
    }


def test_watchlist_item_is_independent_of_snapshots_and_coin_prices(user):
    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()
    item = WatchlistItem.objects.create(user=user, symbol="BTC")
    snapshot = Snapshot.objects.create()
    coin = CoinPrice.objects.create(
        snapshot=snapshot,
        name="Bitcoin",
        symbol="BTC",
        price=1,
        change_24h=0,
        total_volume=1,
        market_cap=1,
    )

    snapshot.delete()

    assert not CoinPrice.objects.filter(pk=coin.pk).exists()
    assert WatchlistItem.objects.get(pk=item.pk).symbol == "BTC"
