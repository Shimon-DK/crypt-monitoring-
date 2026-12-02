"""Готовые ответы аналитики: один атомарный набор, ревизия и жесткий TTL."""

import json
import logging
from collections.abc import Callable
from datetime import UTC
from typing import Any
from uuid import uuid4

from django.core.cache import caches
from django_redis import get_redis_connection
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from . import services
from .models import Snapshot
from .serializers import CoinPriceSerializer, MarketStatsSerializer

ANALYTICS_TTL = 4200
STATE_KEY = "v1:state"
_METRICS = {"market_stats", "top_movers", "volume_leaders"}
logger = logging.getLogger(__name__)

# Ревизия и payload имеют общий срок жизни. Отсутствие hash создает новую
# ревизию, поэтому старый расчет не может воскресить истекший набор.
_READ = """
local revision = redis.call('HGET', KEYS[1], 'revision')
if not revision then
    revision = ARGV[1]
    redis.call('HSET', KEYS[1], 'revision', revision)
    redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return {revision, redis.call('HGET', KEYS[1], 'payload') or ''}
"""

_PUBLISH = """
if redis.call('HGET', KEYS[1], 'revision') ~= ARGV[1] then
    return 0
end
local rank = redis.call('HGET', KEYS[1], 'rank')
if rank and rank >= ARGV[2] then
    return 0
end
redis.call('HSET', KEYS[1], 'rank', ARGV[2], 'payload', ARGV[3])
redis.call('EXPIRE', KEYS[1], ARGV[4])
return 1
"""

_INVALIDATE = """
redis.call('DEL', KEYS[1])
redis.call('HSET', KEYS[1], 'revision', ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[2])
return 1
"""


def _connection() -> Redis:
    client: Redis = get_redis_connection("analytics")
    return client


def _key() -> str:
    return caches["analytics"].make_key(STATE_KEY)


def _run(script: str, *arguments: str | int) -> Any:
    # Script возвращает динамический ответ Redis и восстанавливает EVALSHA
    # после потери загруженных скриптов. Соединения принадлежат pool alias.
    try:
        return _connection().register_script(script)(
            keys=[_key()], args=list(arguments)
        )
    except (RedisConnectionError, RedisTimeoutError):
        # IGNORE_EXCEPTIONS backend не распространяется на прямые вызовы Redis.
        return None


def read_analytics() -> tuple[str | None, dict[str, Any] | None]:
    """Прочитать набор или получить ревизию до начала расчета в PostgreSQL."""
    result = _run(_READ, uuid4().hex, ANALYTICS_TTL)
    if result is None:
        return None, None
    revision, payload = result
    return revision.decode(), json.loads(payload) if payload else None


def get_revision() -> str | None:
    """Получить общую ревизию без PostgreSQL и разбора набора аналитики."""
    result = _run(_READ, uuid4().hex, ANALYTICS_TTL)
    return result[0].decode() if result is not None else None


def _snapshot_rank(snapshot: Snapshot | None) -> str:
    if snapshot is None:
        return ""
    timestamp = snapshot.created_at.astimezone(UTC).isoformat(timespec="microseconds")
    # Строка сохраняет точный порядок signed bigint без округления чисел в Lua.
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
    payload = json.dumps(data, allow_nan=False, separators=(",", ":"))
    return bool(
        _run(
            _PUBLISH,
            revision,
            _snapshot_rank(snapshot),
            payload,
            ANALYTICS_TTL,
        )
    )


def invalidate_analytics() -> bool:
    """Сменить ревизию после commit и отклонить все ранее начатые расчеты."""
    return bool(_run(_INVALIDATE, uuid4().hex, ANALYTICS_TTL))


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
