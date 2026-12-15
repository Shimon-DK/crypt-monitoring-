"""Готовые ответы аналитики: один атомарный набор, ревизия и жесткий TTL."""

import json
import logging
from collections.abc import Callable
from datetime import UTC
from typing import Any
from uuid import uuid4

from django.conf import settings
from django.core.cache import caches
from django_redis import get_redis_connection
from django_redis.cache import RedisCache
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from redis.exceptions import WatchError

from . import services
from .models import Snapshot
from .serializers import CoinPriceSerializer, MarketStatsSerializer

ANALYTICS_TTL = 4200
STATE_KEY = "v2:state"
_METRICS = {"market_stats", "top_movers", "volume_leaders"}
logger = logging.getLogger(__name__)


def _connection() -> Redis:
    client: Redis = get_redis_connection("analytics")
    return client


def _key() -> str:
    return caches["analytics"].make_key(STATE_KEY)


def _empty_state() -> dict[str, Any]:
    return {"revision": uuid4().hex, "rank": None, "data": None}


def _read_state() -> dict[str, Any] | None:
    backend = caches["analytics"]
    state: dict[str, Any] | None = backend.get(STATE_KEY)
    if state is None:
        backend.add(STATE_KEY, _empty_state(), timeout=ANALYTICS_TTL)
        state = backend.get(STATE_KEY)
    return state


def read_analytics() -> tuple[str | None, dict[str, Any] | None]:
    """Прочитать набор или получить ревизию до начала расчета в PostgreSQL."""
    state = _read_state()
    return (state["revision"], state["data"]) if state is not None else (None, None)


def get_revision() -> str | None:
    """Получить общую ревизию без PostgreSQL и разбора набора аналитики."""
    state = _read_state()
    return state["revision"] if state is not None else None


def _snapshot_rank(snapshot: Snapshot | None) -> str:
    if snapshot is None:
        return ""
    timestamp = snapshot.created_at.astimezone(UTC).isoformat(timespec="microseconds")
    # Порядок соответствует PostgreSQL: created_at, затем точный signed bigint.
    return f"{timestamp}:{snapshot.pk + 2**63:020d}"


def build_analytics(snapshot: Snapshot | None) -> dict[str, Any]:
    """Рассчитать все ответы для одного выбранного снимка без повторного latest."""
    snapshot_id = snapshot.pk if snapshot is not None else None
    return {
        "market_stats": MarketStatsSerializer(
            services.get_market_stats(snapshot_id=snapshot_id)
        ).data,
        "top_movers": CoinPriceSerializer(
            services.list_top_movers(snapshot_id=snapshot_id), many=True
        ).data,
        "volume_leaders": CoinPriceSerializer(
            services.list_volume_leaders(snapshot_id=snapshot_id), many=True
        ).data,
    }


def publish_analytics(
    *, revision: str, snapshot: Snapshot | None, data: dict[str, Any]
) -> bool:
    """Опубликовать готовый набор после commit, если ревизия еще действительна.

    Ревизию надо получить до чтения PostgreSQL. Равный или старый снимок
    не продлевает TTL. Вызывающий код отвечает за успешный commit.
    """
    if data.keys() != _METRICS:
        raise ValueError("Публикация требует полный набор ответов аналитики.")
    json.dumps(data, allow_nan=False)
    backend: RedisCache = caches["analytics"]
    rank = _snapshot_rank(snapshot)
    try:
        with _connection().pipeline() as pipeline:
            pipeline.watch(_key())
            state = backend.get(STATE_KEY, client=pipeline)
            if state is None or state["revision"] != revision:
                return False
            if state["rank"] is not None and state["rank"] >= rank:
                return False
            pipeline.multi()
            if not backend.set(
                STATE_KEY,
                {"revision": revision, "rank": rank, "data": data},
                timeout=ANALYTICS_TTL,
                client=pipeline,
            ):
                return False
            return bool(pipeline.execute()[0])
    except (RedisConnectionError, RedisTimeoutError, WatchError):
        # WATCH ограждает запись от Admin, другого publisher и истечения ключа.
        return False


def invalidate_analytics() -> bool:
    """Сменить ревизию после commit и отклонить все ранее начатые расчеты."""
    backend: RedisCache = caches["analytics"]
    return bool(backend.set(STATE_KEY, _empty_state(), timeout=ANALYTICS_TTL))


def _latest_snapshot() -> Snapshot | None:
    return (
        Snapshot.objects.only("id", "created_at").order_by("-created_at", "-id").first()
    )


def refresh_analytics(snapshot_id: int, *, ensure_owned: Callable[[], None]) -> bool:
    """После commit обновить набор для сохраненного снимка под SnapshotLock."""
    ensure_owned()
    revision, _ = read_analytics()
    if revision is None:
        logger.warning("Обновление аналитики пропущено: кеш недоступен.")
        return False
    snapshot = _latest_snapshot()
    if snapshot is None or snapshot.pk != snapshot_id:
        # Холодный Redis еще не содержит rank более нового снимка PostgreSQL.
        logger.info("Обновление аналитики пропущено: снимок уже не актуален.")
        return False
    data = build_analytics(snapshot)
    ensure_owned()
    published = publish_analytics(revision=revision, snapshot=snapshot, data=data)
    if not published:
        logger.warning(
            "Публикация аналитики не подтверждена: сбой кеша или устаревший расчет."
        )
    return published


def get_analytics() -> dict[str, Any]:
    revision, cached = read_analytics()
    if settings.PROMETHEUS_ENABLED:
        from .metrics import cache_lookups

        cache_lookups.labels("analytics", "hit" if cached is not None else "miss").inc()
    if cached is not None:
        return cached

    snapshot = _latest_snapshot()
    data = build_analytics(snapshot)
    if revision is not None and not publish_analytics(
        revision=revision, snapshot=snapshot, data=data
    ):
        # Более новый расчет мог победить, пока этот запрос читал PostgreSQL.
        _, winner = read_analytics()
        if winner is not None:
            return winner
    return data
