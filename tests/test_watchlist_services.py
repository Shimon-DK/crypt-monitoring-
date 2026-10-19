from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.db import IntegrityError, connection
from django.db.models import QuerySet

from crypto.models import WatchlistItem
from crypto.services import (
    DuplicateWatchlistItemError,
    InvalidSymbolError,
    UnknownSymbolError,
    WatchlistItemNotFoundError,
    add_watchlist_item,
    list_watchlist_items,
    remove_watchlist_item,
)
from providers import CryptoDataSource, ProviderUnavailableError

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def require_postgresql():
    assert connection.vendor == "postgresql"


@pytest.fixture
def user(django_user_model):
    return django_user_model.objects.create_user(username="user_a")


@pytest.fixture
def other_user(django_user_model):
    return django_user_model.objects.create_user(username="user_b")


@pytest.fixture
def provider():
    provider = Mock(spec=CryptoDataSource)
    provider.symbol_exists.return_value = True
    return provider


def test_add_watchlist_item_persists_for_user(user, provider):
    item = add_watchlist_item(user=user, symbol="ETH", provider=provider)
    saved = WatchlistItem.objects.get(pk=item.pk)

    assert isinstance(item, WatchlistItem)
    assert saved.user == user
    assert saved.symbol == "ETH"
    provider.symbol_exists.assert_called_once_with("ETH")


@pytest.mark.parametrize("symbol", ["btc", "BTC", " bTc "])
def test_add_normalizes_symbol_before_provider_and_persistence(user, provider, symbol):
    item = add_watchlist_item(user=user, symbol=symbol, provider=provider)
    item.refresh_from_db()

    assert item.symbol == "BTC"
    provider.symbol_exists.assert_called_once_with("BTC")


@pytest.mark.parametrize(
    "symbol", [None, 1, True, 1.5, [], {}, b"BTC", "", "   ", "\t\n"]
)
def test_invalid_symbol_does_not_call_provider_or_create_item(user, provider, symbol):
    with pytest.raises(InvalidSymbolError):
        add_watchlist_item(user=user, symbol=symbol, provider=provider)

    provider.symbol_exists.assert_not_called()
    assert not WatchlistItem.objects.exists()


@pytest.mark.parametrize("symbol", ["X" * 21, "  " + "X" * 21 + "  ", "ß" * 11])
def test_length_is_validated_after_normalization(user, provider, symbol):
    with pytest.raises(InvalidSymbolError):
        add_watchlist_item(user=user, symbol=symbol, provider=provider)

    provider.symbol_exists.assert_not_called()
    assert not WatchlistItem.objects.exists()


def test_twenty_character_normalized_symbol_is_allowed(user, provider):
    item = add_watchlist_item(user=user, symbol=" " + "x" * 20 + " ", provider=provider)

    assert item.symbol == "X" * 20
    provider.symbol_exists.assert_called_once_with("X" * 20)


def test_unknown_symbol_does_not_create_item(user, provider):
    provider.symbol_exists.return_value = False

    with pytest.raises(UnknownSymbolError):
        add_watchlist_item(user=user, symbol="unknown", provider=provider)

    provider.symbol_exists.assert_called_once_with("UNKNOWN")
    assert not WatchlistItem.objects.exists()


def test_provider_failure_reaches_caller_unchanged(user, provider):
    failure = ProviderUnavailableError("Источник недоступен")
    provider.symbol_exists.side_effect = failure

    with pytest.raises(ProviderUnavailableError) as error:
        add_watchlist_item(user=user, symbol="btc", provider=provider)

    assert error.value is failure
    provider.symbol_exists.assert_called_once_with("BTC")
    assert not WatchlistItem.objects.exists()


@pytest.mark.parametrize("symbol", ["BTC", "btc", " bTc "])
def test_duplicate_does_not_call_provider_again(user, provider, symbol):
    original = add_watchlist_item(user=user, symbol="BTC", provider=provider)

    with pytest.raises(DuplicateWatchlistItemError):
        add_watchlist_item(user=user, symbol=symbol, provider=provider)

    assert list(user.watchlist_items.values_list("pk", flat=True)) == [original.pk]
    provider.symbol_exists.assert_called_once_with("BTC")


def test_same_symbol_is_allowed_for_two_users(user, other_user, provider):
    first = add_watchlist_item(user=user, symbol="btc", provider=provider)
    second = add_watchlist_item(user=other_user, symbol="BTC", provider=provider)

    assert first.user == user
    assert second.user == other_user
    assert first.pk != second.pk
    assert WatchlistItem.objects.filter(symbol="BTC").count() == 2


def test_concurrent_duplicate_uses_database_constraint_and_keeps_transaction_usable(
    user, provider
):
    def insert_competing_item(symbol):
        # Конкурентная запись появляется после предварительной проверки дубля.
        WatchlistItem.objects.create(user=user, symbol=symbol)
        return True

    provider.symbol_exists.side_effect = insert_competing_item

    with pytest.raises(DuplicateWatchlistItemError) as error:
        add_watchlist_item(user=user, symbol="btc", provider=provider)

    assert isinstance(error.value.__cause__, IntegrityError)
    assert list(user.watchlist_items.values_list("symbol", flat=True)) == ["BTC"]
    WatchlistItem.objects.create(user=user, symbol="ETH")
    assert user.watchlist_items.count() == 2


@pytest.mark.parametrize(
    "code, constraint_name",
    [
        (None, None),
        ("23505", "another_unique_constraint"),
        ("23503", "crypto_watchlistitem_user_symbol_uniq"),
    ],
)
def test_unexpected_integrity_error_is_not_duplicate(
    user, provider, monkeypatch, code, constraint_name
):
    class DatabaseErrorStub(Exception):
        pgcode: str
        diag: SimpleNamespace

    failure = IntegrityError("Неожиданная ошибка целостности")
    if code is not None:
        cause = DatabaseErrorStub("Ошибка базы данных")
        cause.pgcode = code
        cause.diag = SimpleNamespace(constraint_name=constraint_name)
        failure.__cause__ = cause
    monkeypatch.setattr(WatchlistItem.objects, "create", Mock(side_effect=failure))

    with pytest.raises(IntegrityError) as error:
        add_watchlist_item(user=user, symbol="BTC", provider=provider)

    assert error.value is failure
    assert not WatchlistItem.objects.exists()


def test_unexpected_integrity_error_is_not_hidden_by_competing_row(
    user, provider, monkeypatch
):
    original_create = QuerySet.create
    failure = IntegrityError("Неожиданная ошибка целостности")

    def insert_competing_item(symbol):
        original_create(WatchlistItem.objects.all(), user=user, symbol=symbol)
        monkeypatch.setattr(QuerySet, "create", Mock(side_effect=failure))
        return True

    provider.symbol_exists.side_effect = insert_competing_item

    with pytest.raises(IntegrityError) as error:
        add_watchlist_item(user=user, symbol="BTC", provider=provider)

    assert error.value is failure
    assert list(user.watchlist_items.values_list("symbol", flat=True)) == ["BTC"]


def test_list_returns_only_own_items(user, other_user):
    own = WatchlistItem.objects.create(user=user, symbol="BTC")
    WatchlistItem.objects.create(user=other_user, symbol="BTC")
    WatchlistItem.objects.create(user=other_user, symbol="ETH")

    queryset = list_watchlist_items(user=user)

    assert isinstance(queryset, QuerySet)
    assert list(queryset.values_list("pk", flat=True)) == [own.pk]
    assert queryset.count() == 1


def test_list_has_stable_id_order_and_supports_slicing(user):
    for item_id, symbol in [(30, "AAA"), (10, "ZZZ"), (20, "BBB")]:
        WatchlistItem.objects.create(id=item_id, user=user, symbol=symbol)

    queryset = list_watchlist_items(user=user)

    assert list(queryset.values_list("id", flat=True)) == [10, 20, 30]
    assert list(queryset[1:3].values_list("id", flat=True)) == [20, 30]


def test_list_is_lazy(user, django_assert_num_queries):
    with django_assert_num_queries(0):
        queryset = list_watchlist_items(user=user)
    later = WatchlistItem.objects.create(user=user, symbol="BTC")

    assert list(queryset) == [later]


def test_empty_list_returns_empty_queryset(user):
    assert list(list_watchlist_items(user=user)) == []


def test_remove_deletes_only_requested_own_item(user, other_user):
    removed = WatchlistItem.objects.create(user=user, symbol="BTC")
    retained = WatchlistItem.objects.create(user=user, symbol="ETH")
    other = WatchlistItem.objects.create(user=other_user, symbol="BTC")

    # Проверяем runtime-контракт None, хотя mypy запрещает сохранять void-результат.
    result = remove_watchlist_item(  # type: ignore[func-returns-value]
        user=user, item_id=removed.pk
    )

    assert result is None
    assert set(WatchlistItem.objects.values_list("pk", flat=True)) == {
        retained.pk,
        other.pk,
    }


def test_repeated_removal_raises_not_found(user):
    item = WatchlistItem.objects.create(user=user, symbol="BTC")
    remove_watchlist_item(user=user, item_id=item.pk)

    with pytest.raises(WatchlistItemNotFoundError):
        remove_watchlist_item(user=user, item_id=item.pk)

    assert not user.watchlist_items.exists()


def test_foreign_and_missing_item_have_identical_error_and_preserve_owner_data(
    user, other_user
):
    own = WatchlistItem.objects.create(user=user, symbol="ETH")
    other = WatchlistItem.objects.create(user=other_user, symbol="BTC")
    messages = []

    for item_id in [other.pk, other.pk + 1000]:
        with pytest.raises(WatchlistItemNotFoundError) as error:
            remove_watchlist_item(user=user, item_id=item_id)
        messages.append(str(error.value))

    assert messages[0] == messages[1]
    assert other_user.watchlist_items.get().pk == other.pk
    assert user.watchlist_items.get().pk == own.pk
