from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict, cast

from django.db import IntegrityError, transaction
from django.db.models import Avg, Max, Min, QuerySet, Sum

from .models import CoinPrice, Snapshot, WatchlistItem

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from django.db.models import CharField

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
    # Модель задает CharField с обязательным целым max_length.
    symbol_field = cast("CharField[str, str]", WatchlistItem._meta.get_field("symbol"))
    max_length = cast(int, symbol_field.max_length)
    if not symbol or len(symbol) > max_length:
        raise InvalidSymbolError(
            f"Symbol должен содержать от 1 до {max_length} символов"
        )

    if WatchlistItem.objects.filter(user=user, symbol=symbol).exists():
        raise DuplicateWatchlistItemError("Монета уже есть в списке отслеживания")

    if not provider.symbol_exists(symbol):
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


def _latest_snapshot_prices() -> QuerySet[CoinPrice]:
    snapshot_id = (
        Snapshot.objects.order_by("-created_at", "-id")
        .values_list("id", flat=True)
        .first()
    )
    if snapshot_id is None:
        return CoinPrice.objects.none()
    return CoinPrice.objects.filter(snapshot_id=snapshot_id)


def get_market_stats() -> MarketStats:
    # Типы полей и имена агрегатов фиксируют структуру динамического ответа ORM.
    return cast(
        MarketStats,
        _latest_snapshot_prices().aggregate(
            min_price=Min("price"),
            max_price=Max("price"),
            avg_price=Avg("price"),
            total_market_cap=Sum("market_cap"),
        ),
    )


def list_top_movers() -> QuerySet[CoinPrice]:
    return _latest_snapshot_prices().order_by("-change_24h", "id")[:10]


def list_volume_leaders() -> QuerySet[CoinPrice]:
    return _latest_snapshot_prices().order_by("-total_volume", "id")[:10]


def filter_coin_prices(
    *,
    queryset: QuerySet[CoinPrice],
    min_price: float | None = None,
    max_price: float | None = None,
) -> QuerySet[CoinPrice]:
    if min_price is not None:
        queryset = queryset.filter(price__gte=min_price)
    if max_price is not None:
        queryset = queryset.filter(price__lte=max_price)
    return queryset
