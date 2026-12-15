"""Ограничения штатного асинхронного обработчика python-logstash-async 4.1."""

import logging

import logstash_async  # type: ignore[import-untyped]
from celery.signals import worker_process_shutdown
from logstash_async.constants import constants  # type: ignore[import-untyped]
from logstash_async.handler import AsynchronousLogstashHandler  # type: ignore[import-untyped]


class LogstashHandler(AsynchronousLogstashHandler):
    def __init__(self):
        constants.SOCKET_TIMEOUT = 1.0
        constants.SOCKET_CLOSE_WAIT_TIMEOUT = 0.5
        constants.QUEUE_CHECK_INTERVAL = 0.25
        constants.QUEUED_EVENTS_FLUSH_INTERVAL = 2.0
        constants.ERROR_LOG_RATE_LIMIT = "2 per minute"
        super().__init__("logstash", 5000, database_path=None, event_ttl=300)
        worker_process_shutdown.connect(self._stop_child)

    def emit(self, record):
        # В 4.1 очередь без лимита, а TTL действует только после переноса в кеш.
        # Поток создаётся лениво в дочернем процессе при первом событии.
        worker = self._worker_thread
        if worker and worker._queue.qsize() + len(logstash_async.EVENT_CACHE) >= 1024:
            return
        try:
            super().emit(record)
        except Exception:
            # Старт потока у библиотеки находится вне её try/except.
            self.handleError(record)

    def handleError(self, record):
        # logging.handleError может напечатать исходные данные записи.
        logging.getLogger("crypto.logstash").warning(
            "Не удалось поставить событие в очередь"
        )

    def _stop_child(self, **kwargs):
        self.close()

    def shutdown(self):
        # Штатный join() не имеет таймаута, в том числе при проблемах DNS.
        worker = self._worker_thread
        if worker is not None and worker.is_alive():
            worker.shutdown()
            worker.join(timeout=2)
            if not worker.is_alive():
                self._reset_worker_thread()
                self._close_transport()
