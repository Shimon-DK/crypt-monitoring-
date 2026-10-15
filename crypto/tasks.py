from celery import shared_task
from celery.utils.time import get_exponential_backoff_interval
from requests.exceptions import ConnectionError, HTTPError, Timeout

from .snapshot_lock import SnapshotLock
from .snapshot_service import collect_market_snapshot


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
    try:
        with SnapshotLock() as lease:
            if not lease.acquired:
                return {"status": "skipped", "reason": "collection_in_progress"}
            return collect_market_snapshot(
                source=source, top=top, retry_requests=False,
                persistence_guard=lease.ensure_owned,
            )
    except (Timeout, ConnectionError, HTTPError) as exc:
        if isinstance(exc, HTTPError):
            response = exc.response
            if response is None or not (
                response.status_code == 429 or 500 <= response.status_code <= 599
            ):
                raise
        countdown = get_exponential_backoff_interval(
            factor=self.retry_backoff,
            retries=self.request.retries,
            maximum=self.retry_backoff_max,
            full_jitter=self.retry_jitter,
        )
        raise self.retry(exc=exc, countdown=countdown)
