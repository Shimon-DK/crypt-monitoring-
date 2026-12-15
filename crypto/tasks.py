import logging
from functools import partial

from celery import shared_task
from celery.exceptions import Retry
from celery.utils.time import get_exponential_backoff_interval
from django.db import transaction
from requests.exceptions import ConnectionError, HTTPError, Timeout

from .analytics_cache import refresh_analytics
from .events import log_event
from .snapshot_lock import SnapshotLock, SnapshotLockError
from .snapshot_service import SnapshotResult, collect_market_snapshot

logger = logging.getLogger(__name__)


def _refresh_after_commit(snapshot_id: int, lease: SnapshotLock | None = None) -> None:
    try:
        if lease is not None:
            refresh_analytics(snapshot_id, ensure_owned=lease.ensure_owned)
        else:
            # Внешняя транзакция могла завершиться после освобождения старого lock.
            with SnapshotLock() as refresh_lease:
                if refresh_lease.acquired:
                    refresh_analytics(
                        snapshot_id, ensure_owned=refresh_lease.ensure_owned
                    )
                else:
                    logger.info("Обновление аналитики пропущено: идет другой сбор.")
    except SnapshotLockError:
        # Снимок уже сохранен; потеря lock не должна повторять сбор у провайдера.
        logger.warning("Обновление аналитики пропущено: владение lock не подтверждено.")


def _is_temporary(exc):
    if isinstance(exc, (Timeout, ConnectionError)):
        return True
    if isinstance(exc, HTTPError) and exc.response is not None:
        return exc.response.status_code == 429 or 500 <= exc.response.status_code <= 599
    return False


@shared_task
def diagnostic_task():
    """Возвращает диагностический ответ без БД и внешних API."""
    return "Диагностическая задача выполнена"


@shared_task(
    bind=True,
    track_started=True,
    retry_backoff=15,
    retry_backoff_max=60,
    retry_jitter=False,
    max_retries=3,
)
def collect_snapshot(self, source="cmc", top=3):
    """Собирает снимок рынка и возвращает результат для JSON."""
    emit = partial(log_event, task_id=self.request.id, provider=source)
    emit(logging.INFO, "snapshot_started")
    try:
        outcome = _collect_snapshot(self, source, top)
    except Retry:
        emit(logging.WARNING, "snapshot_retry")
        raise
    except Exception:
        emit(logging.ERROR, "snapshot_failed")
        raise
    if outcome.get("status") == "skipped":
        emit(logging.WARNING, "snapshot_skipped")
    else:
        emit(logging.INFO, "snapshot_completed")
    return outcome


def _collect_snapshot(self, source, top):
    result: SnapshotResult | None = None
    try:
        with SnapshotLock() as lease:
            if not lease.acquired:
                return {"status": "skipped", "reason": "collection_in_progress"}
            result = collect_market_snapshot(
                source=source,
                top=top,
                retry_requests=False,
                persistence_guard=lease.ensure_owned,
            )
            # При autocommit callback выполняется сразу, пока исходный lock удержан.
            # Внешняя atomic откладывает callback; тогда он получит новый lock.
            callback_lease = (
                None if transaction.get_connection().in_atomic_block else lease
            )
            transaction.on_commit(
                partial(_refresh_after_commit, result["snapshot_id"], callback_lease)
            )
            return result
    except (Timeout, ConnectionError, HTTPError) as exc:
        # После сохранения даже неожиданная HTTP-ошибка refresh не повторяет сбор.
        if result is not None or not _is_temporary(exc):
            raise
        countdown = get_exponential_backoff_interval(
            factor=self.retry_backoff,
            retries=self.request.retries,
            maximum=self.retry_backoff_max,
            full_jitter=self.retry_jitter,
        )
        raise self.retry(exc=exc, countdown=countdown)
