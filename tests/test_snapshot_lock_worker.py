import os
import time
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from celery import Celery
from celery.beat import ScheduleEntry, Scheduler
from celery.contrib.testing.worker import start_worker
from celery.result import AsyncResult
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from redis import Redis
from redis.exceptions import LockNotOwnedError
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from config import celery_app
from crypto import snapshot_lock
from crypto.models import CoinPrice, Snapshot
from crypto.snapshot_lock import SnapshotLock
from crypto.tasks import collect_snapshot
from test_support.worker_process import worker_process

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def real_redis(monkeypatch, isolated_redis_url):
    url = isolated_redis_url
    monkeypatch.setattr(settings, "CELERY_SNAPSHOT_LOCK_URL", url)
    key = "crypt9-lock-test:" + uuid4().hex
    monkeypatch.setattr(snapshot_lock, "LOCK_KEY", key)
    client = Redis.from_url(url, socket_connect_timeout=1, socket_timeout=2)
    try:
        yield client, key, url
    finally:
        try:
            client.delete(key)
        finally:
            client.close()


@pytest.fixture
def worker_app(real_redis, isolated_services):
    _, _, broker = real_redis
    backend = isolated_services.redis_url(1)
    app = Celery("lock-check", broker=broker, backend=backend, set_as_current=False)
    app.conf.update(
        accept_content=["json"],
        task_serializer="json",
        result_serializer="json",
        worker_hijack_root_logger=False,
        worker_enable_remote_control=False,
    )
    task = app.tasks[collect_snapshot.name]
    queues = ["crypt9-lock-" + uuid4().hex for _ in range(2)]
    results: list[AsyncResult[object]] = []
    try:
        yield SimpleNamespace(task=task, queues=queues, results=results)
    finally:
        try:
            for result in results:
                result.forget()
        finally:
            try:
                app.close()
            finally:
                celery_app.set_current()
                celery_app.set_default()


@pytest.fixture
def workers(worker_app):
    with start_worker(
        worker_app.task.app,
        pool="solo",
        concurrency=1,
        queues=worker_app.queues,
        hostname=worker_app.queues[0],
        perform_ping_check=False,
        loglevel="CRITICAL",
        shutdown_timeout=15,
    ):
        yield worker_app


@pytest.fixture
def parallel_workers(worker_app, real_redis, isolated_services):
    _, key, _ = real_redis
    with (
        worker_process(
            isolated_services,
            database=connection.settings_dict["NAME"],
            queue=worker_app.queues[1],
            lock_key=key,
        ) as child,
        start_worker(
            worker_app.task.app,
            pool="solo",
            concurrency=1,
            queues=[worker_app.queues[0]],
            hostname=worker_app.queues[0],
            perform_ping_check=False,
            loglevel="CRITICAL",
            shutdown_timeout=15,
        ),
    ):
        worker_app.child = child
        yield worker_app
    assert child.process.returncode == 0
    assert not child.forced


def submit(workers, index):
    result = workers.task.apply_async(
        kwargs={"source": "coingecko"},
        queue=workers.queues[index],
    )
    workers.results.append(result)
    return result


def test_beat_and_api_workers_collect_once(
    api_url, parallel_workers, monkeypatch, assets
):
    entered = Event()
    finish = Event()
    mutex = Lock()
    calls = []

    def fetch(provider):
        with mutex:
            calls.append(parallel_workers.task.request.hostname)
        entered.set()
        assert finish.wait(20), "Проверка второго worker не завершилась"
        return assets

    monkeypatch.setattr("providers.CoinMarketCapProvider._get_assets", fetch)
    monkeypatch.setenv("COINMARKETCAP_API_KEY", "lock-test-key")
    assert parallel_workers.child.pid != os.getpid()
    assert parallel_workers.child.process.poll() is None
    monkeypatch.setattr("crypto.views.collect_snapshot", parallel_workers.task)
    monkeypatch.setattr("crypto.views.celery_app", parallel_workers.task.app)
    parallel_workers.task.app.conf.task_default_queue = parallel_workers.queues[1]
    user = get_user_model().objects.create_user(username="lock-staff", is_staff=True)
    api = APIClient()
    api.credentials(HTTP_AUTHORIZATION="Bearer " + str(AccessToken.for_user(user)))
    scheduler = Scheduler(app=parallel_workers.task.app, lazy=True)
    entry = ScheduleEntry(
        name="collect-snapshot",
        task=parallel_workers.task.name,
        kwargs={"source": "cmc", "top": 3},
        options={"queue": parallel_workers.queues[0]},
        app=parallel_workers.task.app,
    )
    first = scheduler.apply_async(entry, advance=False)
    parallel_workers.results.append(first)
    try:
        assert entered.wait(10), "Первый worker не начал сбор"
        response = api.post(api_url("snapshot-task-create"), {}, format="json")
        assert response.status_code == 202
        task_id = response.json()["task_id"]
        second = parallel_workers.task.app.AsyncResult(task_id)
        parallel_workers.results.append(second)
        assert second.get(timeout=10) == {
            "status": "skipped",
            "reason": "collection_in_progress",
        }
        assert second.state == "SUCCESS"
        response = api.get(api_url("task-status", task_id=task_id))
        assert response.status_code == 200
        assert response.json() == {
            "task_id": task_id,
            "state": "SUCCESS",
            "result": {"status": "skipped", "reason": "collection_in_progress"},
        }
        assert len(calls) == 1
        assert not Snapshot.objects.exists()
        finish.set()
        data = first.get(timeout=10)
        assert data == {"snapshot_id": Snapshot.objects.get().pk, "coins_count": 4}
        assert CoinPrice.objects.count() == 4
        print("Beat и API с JWT: HTTP 202, один снимок, GET SUCCESS/skipped")
    finally:
        finish.set()
        scheduler.close()


def test_sequential_tasks_create_separate_snapshots(workers, monkeypatch, assets):
    fetch = Mock(return_value=assets)
    monkeypatch.setattr("providers.CoinGeckoProvider._get_assets", fetch)
    first = submit(workers, 0).get(timeout=10)
    second = submit(workers, 1).get(timeout=10)
    assert first["snapshot_id"] != second["snapshot_id"]
    assert Snapshot.objects.count() == 2
    assert CoinPrice.objects.count() == 8
    assert fetch.call_count == 2


def test_real_renewal_and_owner_checked_release(real_redis, settings, monkeypatch):
    client, key, _ = real_redis
    settings.CELERY_SNAPSHOT_LOCK_TTL = 5
    settings.CELERY_SNAPSHOT_LOCK_RENEW_INTERVAL = 0.05
    renewed = Event()
    with SnapshotLock() as lease:
        assert 0 < client.pttl(key) <= 5000
        assert lease._lock is not None
        original_extend = lease._lock.extend

        def extend(*args, **kwargs):
            result = original_extend(*args, **kwargs)
            renewed.set()
            return result

        monkeypatch.setattr(lease._lock, "extend", extend)
        client.pexpire(key, 1000)
        assert renewed.wait(3), "Redis не подтвердил продление"
        assert client.pttl(key) > 1000
        lease.ensure_owned()
    assert not client.exists(key)
    assert lease._thread is not None
    assert not lease._thread.is_alive()


def test_ttl_releases_abandoned_lock(real_redis):
    client, key, _ = real_redis
    abandoned = client.lock(key, timeout=10)
    assert abandoned.acquire(blocking=False)
    assert 0 < client.pttl(key) <= 10000
    client.pexpire(key, 1)
    deadline = time.monotonic() + 3
    while client.exists(key) and time.monotonic() < deadline:
        Event().wait(0.01)
    successor = client.lock(key, timeout=10)
    assert successor.acquire(blocking=False)
    successor.release()


def test_old_owner_cannot_extend_or_release_new_lock(real_redis):
    client, key, _ = real_redis
    old = client.lock(key, timeout=10)
    assert old.acquire(blocking=False)
    client.pexpire(key, 0)
    new = client.lock(key, timeout=10)
    assert new.acquire(blocking=False)
    try:
        token = client.get(key)
        with pytest.raises(LockNotOwnedError):
            old.extend(10, replace_ttl=True)
        with pytest.raises(LockNotOwnedError):
            old.release()
        assert client.get(key) == token
        assert new.owned()
    finally:
        new.release()


def test_real_owner_loss_prevents_persistence(real_redis, monkeypatch, assets):
    client, key, _ = real_redis

    def fetch(provider):
        client.set(key, "другой-владелец", px=30000)
        return assets

    monkeypatch.setattr("providers.CoinGeckoProvider._get_assets", fetch)
    result = collect_snapshot.apply(kwargs={"source": "coingecko"}, throw=False)
    assert result.state == "FAILURE"
    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()
    assert client.get(key).decode() == "другой-владелец"
