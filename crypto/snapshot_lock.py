"""Блокировка сбора с проверкой владельца и продлением срока действия."""

import logging
import math
from threading import Event, Thread
from types import TracebackType
from typing import Literal, cast
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.lock import Lock
from redis.retry import Retry

logger = logging.getLogger(__name__)
LOCK_KEY = "crypt-monitoring:snapshot:collection-lock"


class SnapshotLockError(RuntimeError):
    """Сбор запрещен, если владение блокировкой не подтверждено."""


class SnapshotLock:
    """Управляет одной попыткой сбора и ресурсами продления блокировки."""

    def __init__(self) -> None:
        self.ttl = settings.CELERY_SNAPSHOT_LOCK_TTL
        self.interval = settings.CELERY_SNAPSHOT_LOCK_RENEW_INTERVAL
        if not (
            math.isfinite(self.ttl)
            and math.isfinite(self.interval)
            and 0 < self.interval < self.ttl
        ):
            raise ImproperlyConfigured(
                "Интервал продления должен быть положительным и меньше TTL."
            )
        self.acquired = False
        self._client: Redis | None = None
        self._lock: Lock | None = None
        self._thread: Thread | None = None
        self._stop = Event()
        self._lost = Event()

    def __enter__(self) -> "SnapshotLock":
        try:
            self._client = Redis.from_url(
                settings.CELERY_SNAPSHOT_LOCK_URL,
                socket_connect_timeout=settings.CELERY_REDIS_SOCKET_CONNECT_TIMEOUT,
                socket_timeout=settings.CELERY_REDIS_SOCKET_TIMEOUT,
                retry=Retry(NoBackoff(), 0),
            )
            self._lock = self._client.lock(
                LOCK_KEY,
                timeout=self.ttl,
                blocking=False,
                thread_local=False,
            )
            self.acquired = self._lock.acquire(token=uuid4().hex)
            if self.acquired:
                thread = Thread(target=self._renew, daemon=True)
                thread.start()
                self._thread = thread
            return self
        except BaseException as exc:
            # При отказе входа Python не вызывает выход из контекста.
            self._cleanup()
            if isinstance(exc, RedisError):
                raise SnapshotLockError(
                    "Не удалось получить блокировку сбора."
                ) from exc
            raise

    def _renew(self) -> None:
        try:
            while not self._stop.wait(self.interval):
                # Поток запускается только после создания и захвата lock.
                cast(Lock, self._lock).extend(self.ttl, replace_ttl=True)
        except RedisError:
            self._lost.set()
            logger.warning("Не удалось продлить блокировку сбора.")
        finally:
            if not self._stop.is_set():
                self._lost.set()

    def ensure_owned(self) -> None:
        """Запрещает сохранение после потери или неопределенности владения."""
        if self._lost.is_set() or not self.acquired:
            raise SnapshotLockError("Владение блокировкой сбора потеряно.")
        try:
            # acquired возможен только после успешного создания lock.
            owned = cast(Lock, self._lock).owned()
        except RedisError as exc:
            self._lost.set()
            raise SnapshotLockError(
                "Не удалось проверить владельца блокировки."
            ) from exc
        if not owned:
            self._lost.set()
            raise SnapshotLockError("Владение блокировкой сбора потеряно.")

    def _cleanup(self) -> bool:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        failed = False
        try:
            if self.acquired:
                try:
                    # acquired подтверждает, что объект lock уже создан.
                    cast(Lock, self._lock).release()
                except RedisError:
                    failed = True
                    logger.warning("Не удалось освободить блокировку сбора.")
        finally:
            if self._client is not None:
                try:
                    self._client.close()
                except RedisError:
                    failed = True
                    logger.warning("Не удалось закрыть подключение блокировки.")
        return failed

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]:
        failed = self._cleanup()
        if failed and exc is not None:
            raise SnapshotLockError(
                "Очистка блокировки не подтверждена, повтор сбора запрещен."
            ) from exc
        return False
