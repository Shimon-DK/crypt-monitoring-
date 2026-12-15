from __future__ import annotations

import logging
from enum import Enum
from typing import TYPE_CHECKING, TypedDict, cast

from django.db import IntegrityError, transaction
from django.db.models import Avg, Max, Min, QuerySet, Sum

from providers import CoinGeckoProvider, CoinMarketCapProvider, ProviderUnavailableError

from .events import log_event
from .models import SYMBOL_MAX_LENGTH, CoinPrice, Snapshot, WatchlistItem

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from providers import CryptoDataSource


class MarketStats(TypedDict):
    min_price: float | None
    max_price: float | None
    avg_price: float | None
    total_market_cap: float | None


class WatchlistError(Exception):
    pass


class InvalidSymbolError(WatchlistError):
    pass


class DuplicateWatchlistItemError(WatchlistError):
    pass


class UnknownSymbolError(WatchlistError):
    pass


class WatchlistItemNotFoundError(WatchlistError):
    pass


def add_watchlist_item(
    *, user: User, symbol: object, provider: CryptoDataSource
) -> WatchlistItem:
    if not isinstance(symbol, str):
        raise InvalidSymbolError("Symbol должен быть строкой")
    symbol = symbol.strip().upper()
    if not symbol or len(symbol) > SYMBOL_MAX_LENGTH:
        raise InvalidSymbolError(
            f"Symbol должен содержать от 1 до {SYMBOL_MAX_LENGTH} символов"
        )

    if WatchlistItem.objects.filter(user=user, symbol=symbol).exists():
        raise DuplicateWatchlistItemError("Монета уже есть в списке отслеживания")

    source = "other"
    if isinstance(provider, CoinGeckoProvider):
        source = "coingecko"
    elif isinstance(provider, CoinMarketCapProvider):
        source = "cmc"
    log_event(
        logging.INFO, "validate_symbol", user_id=user.pk, symbol=symbol, provider=source
    )
    try:
        known = provider.symbol_exists(symbol)
    except ProviderUnavailableError:
        log_event(
            logging.ERROR,
            "provider_error",
            user_id=user.pk,
            symbol=symbol,
            provider=source,
        )
        raise
    if not known:
        log_event(
            logging.WARNING,
            "symbol_unknown",
            user_id=user.pk,
            symbol=symbol,
            provider=source,
        )
        raise UnknownSymbolError("Монета не найдена у провайдера")

    try:
        with transaction.atomic():
            return WatchlistItem.objects.create(user=user, symbol=symbol)
    except IntegrityError as exc:
        cause = exc.__cause__
        constraint_name = getattr(getattr(cause, "diag", None), "constraint_name", None)
        if (
            getattr(cause, "pgcode", None) == "23505"
            and constraint_name == "crypto_watchlistitem_user_symbol_uniq"
        ):
            raise DuplicateWatchlistItemError(
                "Монета уже есть в списке отслеживания"
            ) from exc
        raise


def list_watchlist_items(*, user: User) -> QuerySet[WatchlistItem]:
    return WatchlistItem.objects.filter(user=user).order_by("id")


def remove_watchlist_item(*, user: User, item_id: int | str) -> None:
    deleted_count, _ = WatchlistItem.objects.filter(user=user, id=item_id).delete()
    if deleted_count == 0:
        raise WatchlistItemNotFoundError("Запись списка отслеживания не найдена")


class _SnapshotChoice(Enum):
    LATEST = "latest"


def _latest_snapshot_prices(
    snapshot_id: int | None | _SnapshotChoice = _SnapshotChoice.LATEST,
) -> QuerySet[CoinPrice]:
    # Пропущенный аргумент выбирает последний снимок; явный None означает пустую БД.
    if snapshot_id is _SnapshotChoice.LATEST:
        snapshot_id = (
            Snapshot.objects.order_by("-created_at", "-id")
            .values_list("id", flat=True)
            .first()
        )
    if snapshot_id is None:
        return CoinPrice.objects.none()
    return CoinPrice.objects.filter(snapshot_id=snapshot_id)


def get_market_stats(
    *,
    snapshot_id: int | None | _SnapshotChoice = _SnapshotChoice.LATEST,
) -> MarketStats:
    # Типы полей и имена агрегатов фиксируют структуру динамического ответа ORM.
    return cast(
        MarketStats,
        _latest_snapshot_prices(snapshot_id).aggregate(
            min_price=Min("price"),
            max_price=Max("price"),
            avg_price=Avg("price"),
            total_market_cap=Sum("market_cap"),
        ),
    )


def list_top_movers(
    *,
    snapshot_id: int | None | _SnapshotChoice = _SnapshotChoice.LATEST,
) -> QuerySet[CoinPrice]:
    return _latest_snapshot_prices(snapshot_id).order_by("-change_24h", "id")[:10]


def list_volume_leaders(
    *,
    snapshot_id: int | None | _SnapshotChoice = _SnapshotChoice.LATEST,
) -> QuerySet[CoinPrice]:
    return _latest_snapshot_prices(snapshot_id).order_by("-total_volume", "id")[:10]
