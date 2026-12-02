import os
from contextlib import nullcontext
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
import requests
from celery import Celery, signals
from celery.contrib.testing.worker import start_worker
from django.conf import settings
from django.db import DatabaseError
from redis.exceptions import ConnectionError as RedisConnectionError

from config import celery_app
from crypto import analytics_cache
from crypto.models import CoinPrice, Snapshot
from crypto.tasks import collect_snapshot
from test_support.isolation import IsolationError

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def worker_task(monkeypatch, isolated_services):
    broker = os.environ.get("CRYPT9_TEST_REDIS_URL", "memory://")
    if broker == "memory://":
        backend = "cache+memory://"
        lease = Mock(acquired=True)
        monkeypatch.setattr("crypto.tasks.SnapshotLock", lambda: nullcontext(lease))
    else:
        isolated_services.validate_redis_url(broker)
        backend = isolated_services.redis_url(1)
        monkeypatch.setattr(settings, "CELERY_SNAPSHOT_LOCK_URL", broker)
    app = Celery("retry-check", broker=broker, backend=backend, set_as_current=False)
    app.conf.update(
        accept_content=["json"],
        task_serializer="json",
        result_serializer="json",
        worker_hijack_root_logger=False,
    )
    task = app.tasks[collect_snapshot.name]
    # Ускоряем только тестовый worker, сохраняя настоящий механизм Retry.
    monkeypatch.setattr(task, "retry_backoff", 1)
    monkeypatch.setattr(task, "retry_backoff_max", 2)
    state = SimpleNamespace(task=task, queue="crypt9-retry-" + uuid4().hex, results=[])
    try:
        with start_worker(
            app,
            pool="solo",
            concurrency=1,
            queues=[state.queue],
            perform_ping_check=False,
            loglevel="CRITICAL",
            shutdown_timeout=15,
        ):
            yield state
    finally:
        try:
            for result in state.results:
                result.forget()
        finally:
            try:
                app.close()
            finally:
                celery_app.set_current()
                celery_app.set_default()


def submit(worker):
    result = worker.task.apply_async(
        kwargs={"source": "coingecko", "top": 1}, queue=worker.queue
    )
    worker.results.append(result)
    return result


def test_analytics_outage_keeps_real_worker_success_without_provider_retry(
    worker_task, monkeypatch, assets
):
    previous = analytics_cache.get_analytics()
    fetch = Mock(return_value=assets)
    retry = Mock(side_effect=AssertionError("Повтор сбора запрещен"))
    monkeypatch.setattr("providers.CoinGeckoProvider._get_assets", fetch)
    monkeypatch.setattr(worker_task.task, "retry", retry)
    with monkeypatch.context() as fault:
        fault.setattr(
            analytics_cache,
            "_connection",
            Mock(side_effect=RedisConnectionError("synthetic analytics outage")),
        )
        result = submit(worker_task)
        data = result.get(timeout=15, disable_sync_subtasks=False)
        assert result.state == "SUCCESS"
    assert data == {"snapshot_id": Snapshot.objects.get().pk, "coins_count": 4}
    assert analytics_cache.read_analytics()[1] == previous
    assert CoinPrice.objects.count() == 4
    fetch.assert_called_once()
    retry.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "redis://127.0.0.1/0",
        "redis://127.0.0.1:6379/0",
        "redis://127.0.0.1:0/0",
        "redis://127.0.0.1:65536/0",
        "redis://127.0.0.1:invalid/0",
        "http://127.0.0.1:6380/0",
        "amqp://127.0.0.1:6380/0",
        "rediss://127.0.0.1:6380/0",
        "redis://localhost:6380/0",
        "redis://example.com:6380/0",
        "redis://127.0.0.1:6380/0?port=6379",
    ],
)
def test_invalid_redis_url_is_rejected_before_worker(
    monkeypatch, url, isolated_services
):
    monkeypatch.setenv("CRYPT9_TEST_REDIS_URL", url)
    create_app = Mock()
    monkeypatch.setattr(__name__ + ".Celery", create_app)

    with pytest.raises(IsolationError):
        # Pytest сохраняет функцию фикстуры динамически, без атрибута в stubs.
        next(getattr(worker_task, "__wrapped__")(monkeypatch, isolated_services))

    create_app.assert_not_called()


@pytest.mark.parametrize("failure", ["forget", "close"])
def test_cleanup_restores_application_after_failure(
    monkeypatch, failure, isolated_services
):
    monkeypatch.setenv("CRYPT9_TEST_REDIS_URL", "memory://")
    app = Mock()
    app.tasks = {collect_snapshot.name: Mock()}
    monkeypatch.setattr(__name__ + ".Celery", Mock(return_value=app))
    monkeypatch.setattr(__name__ + ".start_worker", lambda *a, **kw: nullcontext())
    restore_current = Mock()
    restore_default = Mock()
    monkeypatch.setattr(celery_app, "set_current", restore_current)
    monkeypatch.setattr(celery_app, "set_default", restore_default)
    fixture = getattr(worker_task, "__wrapped__")(monkeypatch, isolated_services)
    state = next(fixture)
    result = Mock()
    state.results.append(result)
    error = RuntimeError("Тестовый отказ очистки")
    (result.forget if failure == "forget" else app.close).side_effect = error

    with pytest.raises(RuntimeError) as raised:
        fixture.close()

    assert raised.value is error
    app.close.assert_called_once()
    restore_current.assert_called_once()
    restore_default.assert_called_once()


def test_worker_recovers_from_retry_without_partial_snapshot(
    worker_task, monkeypatch, assets
):
    reached_retry = Event()
    release_retry = Event()
    attempts = []
    retries = []

    def fetch_assets(self):
        attempts.append(worker_task.task.request.retries)
        if len(attempts) == 1:
            raise requests.exceptions.Timeout("Тестовый таймаут")
        return assets

    def on_retry(sender, request, **kwargs):
        retries.append(request.retries)
        reached_retry.set()
        assert release_retry.wait(10), "Проверка состояния RETRY не завершилась"

    monkeypatch.setattr("providers.CoinGeckoProvider._get_assets", fetch_assets)
    signals.task_retry.connect(on_retry, sender=worker_task.task, weak=False)
    try:
        result = submit(worker_task)
        assert reached_retry.wait(10), "Worker не перешел в RETRY"
        assert result.state == "RETRY"
        assert not Snapshot.objects.exists()
        assert not CoinPrice.objects.exists()
        print("Состояние RETRY: Snapshot=0, CoinPrice=0", flush=True)
        release_retry.set()

        data = result.get(timeout=30)

        assert result.state == "SUCCESS"
        assert data == {"snapshot_id": Snapshot.objects.get().pk, "coins_count": 4}
        assert CoinPrice.objects.count() == 4
        assert attempts == [0, 1]
        assert retries == [0]
        print("Состояние SUCCESS:", data, flush=True)
    finally:
        release_retry.set()
        signals.task_retry.disconnect(on_retry, sender=worker_task.task)


def test_worker_exhaustion_is_failure_after_four_attempts(worker_task, monkeypatch):
    attempts = []
    retries = []

    def fetch_assets(self):
        attempts.append(worker_task.task.request.retries)
        raise requests.exceptions.Timeout("Тестовый таймаут")

    def on_retry(sender, request, **kwargs):
        retries.append(request.retries)

    monkeypatch.setattr("providers.CoinGeckoProvider._get_assets", fetch_assets)
    signals.task_retry.connect(on_retry, sender=worker_task.task, weak=False)
    try:
        result = submit(worker_task)
        error = result.get(timeout=30, propagate=False)

        assert result.state == "FAILURE"
        assert isinstance(error, requests.exceptions.Timeout)
        assert attempts == [0, 1, 2, 3]
        assert retries == [0, 1, 2]
        assert not Snapshot.objects.exists()
        assert not CoinPrice.objects.exists()
        print("Состояние FAILURE после 4 попыток и 3 повторов", flush=True)
    finally:
        signals.task_retry.disconnect(on_retry, sender=worker_task.task)


def test_worker_does_not_retry_partial_database_failure(
    worker_task, monkeypatch, assets
):
    fetch = Mock(return_value=assets)
    monkeypatch.setattr("providers.CoinGeckoProvider._get_assets", fetch)
    original_bulk_create = CoinPrice.objects.bulk_create
    retries = []

    def fail_after_insert(coins):
        original_bulk_create(coins[:1])
        raise DatabaseError("Тестовая ошибка после первой записи")

    def on_retry(sender, **kwargs):
        retries.append(True)

    monkeypatch.setattr(CoinPrice.objects, "bulk_create", fail_after_insert)
    signals.task_retry.connect(on_retry, sender=worker_task.task, weak=False)
    try:
        result = submit(worker_task)
        error = result.get(timeout=30, propagate=False)

        assert result.state == "FAILURE"
        assert isinstance(error, DatabaseError)
        fetch.assert_called_once()
        assert retries == []
        assert not Snapshot.objects.exists()
        assert not CoinPrice.objects.exists()
    finally:
        signals.task_retry.disconnect(on_retry, sender=worker_task.task)
