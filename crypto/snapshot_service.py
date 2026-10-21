"""Общий сбор и атомарное сохранение снимка рынка."""

import os
from collections.abc import Callable
from typing import TypedDict

from django.db import transaction

from providers import CoinGeckoProvider, CoinMarketCapProvider, CryptoDataSource
from service import CryptoAnalysisService

from .models import CoinPrice, Snapshot

SNAPSHOT_SOURCES = ("coingecko", "cmc")


class SnapshotSourceError(ValueError):
    """Ошибка выбора источника или отсутствующий ключ провайдера."""


class SnapshotResult(TypedDict):
    snapshot_id: int
    coins_count: int


def collect_market_snapshot(
    *,
    source: str = "cmc",
    top: int = 3,
    retry_requests: bool = True,
    persistence_guard: Callable[[], None] | None = None,
) -> SnapshotResult:
    """Собирает все монеты и возвращает ID снимка и число сохраненных цен."""
    if source not in SNAPSHOT_SOURCES:
        raise SnapshotSourceError("source должен быть coingecko или cmc")
    provider: CryptoDataSource
    if source == "cmc":
        api_key = os.environ.get("COINMARKETCAP_API_KEY")
        if not api_key:
            raise SnapshotSourceError("COINMARKETCAP_API_KEY не найден в .env")
        provider = CoinMarketCapProvider(api_key, retry_requests=retry_requests)
    else:
        provider = CoinGeckoProvider(retry_requests=retry_requests)

    result = CryptoAnalysisService(provider).run(top=top)
    coins = result["coins"]
    with transaction.atomic():
        if persistence_guard is not None:
            persistence_guard()
        snapshot = Snapshot.objects.create()
        CoinPrice.objects.bulk_create(
            [
                CoinPrice(
                    snapshot=snapshot,
                    name=coin["name"],
                    symbol=coin["symbol"],
                    price=coin["price"],
                    change_24h=coin["change_24h"],
                    total_volume=coin["total_volume"],
                    market_cap=coin["market_cap"],
                )
                for coin in coins
            ]
        )
        if persistence_guard is not None:
            persistence_guard()
    return {"snapshot_id": snapshot.pk, "coins_count": len(coins)}
