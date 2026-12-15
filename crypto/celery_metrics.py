"""Подключается только через --include в контейнере Celery worker."""

import os
from time import monotonic

from celery import signals, states
from prometheus_client import (
    CollectorRegistry,
    Histogram,
    multiprocess,
    start_http_server,
)

duration = Histogram(
    "crypto_collect_snapshot_duration_seconds",
    "Длительность завершившейся попытки сбора снимка в секундах",
)


@signals.task_prerun.connect
def start_collection(sender, **kwargs):
    if sender.name == "crypto.tasks.collect_snapshot":
        sender.request.collection_started = monotonic()


@signals.task_postrun.connect
def finish_collection(sender, state, retval, **kwargs):
    if sender.name != "crypto.tasks.collect_snapshot":
        return
    started = getattr(sender.request, "collection_started", None)
    if started is None or state not in (states.SUCCESS, states.FAILURE):
        return
    if isinstance(retval, dict) and retval.get("status") == "skipped":
        return
    duration.observe(monotonic() - started)


@signals.worker_ready.connect
def start_exporter(sender, **kwargs):
    # worker_ready вызывается в родительском процессе, после создания пула.
    if not os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        return
    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry)
    server, thread = start_http_server(9808, registry=registry)

    @signals.worker_shutdown.connect(weak=False)
    def stop_exporter(**kwargs):
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
