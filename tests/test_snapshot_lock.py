from threading import Event
from unittest.mock import Mock

import pytest
import requests
from celery.exceptions import Retry
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from redis.exceptions import ConnectionError, LockNotOwnedError

from crypto.models import CoinPrice, Snapshot
from crypto.snapshot_lock import LOCK_KEY, SnapshotLock, SnapshotLockError
from crypto.tasks import collect_snapshot


@pytest.fixture
def redis_client(monkeypatch):
    client = Mock()
    client.lock.return_value.acquire.return_value = True
    client.lock.return_value.owned.return_value = True
    factory = Mock(return_value=client)
    monkeypatch.setattr("crypto.snapshot_lock.Redis.from_url", factory)
    client.factory = factory
    return client


def test_lock_defaults():
    assert settings.CELERY_SNAPSHOT_LOCK_TTL == 300
    assert settings.CELERY_SNAPSHOT_LOCK_RENEW_INTERVAL == 30


@pytest.mark.parametrize(
    "ttl, interval", [(0, 1), (-1, 1), (30, 30), (30, 0), (300, float("nan"))]
)
def test_invalid_lease_configuration(settings, ttl, interval):
    settings.CELERY_SNAPSHOT_LOCK_TTL = ttl
    settings.CELERY_SNAPSHOT_LOCK_RENEW_INTERVAL = interval
    with pytest.raises(ImproperlyConfigured):
        SnapshotLock()


def test_nonblocking_acquisition_and_cleanup(redis_client):
    with SnapshotLock() as lease:
        assert lease.acquired
        lease.ensure_owned()
        thread = lease._thread
        assert thread is not None
        redis_client.lock.assert_called_once_with(
            LOCK_KEY,
            timeout=300,
            blocking=False,
            thread_local=False,
        )
        parameters = redis_client.factory.call_args.kwargs
        assert redis_client.factory.call_args.args == (
            settings.CELERY_SNAPSHOT_LOCK_URL,
        )
        assert parameters["socket_connect_timeout"] == 2
        assert parameters["socket_timeout"] == 3
        assert parameters["retry"]._retries == 0
    assert not thread.is_alive()
    redis_client.lock.return_value.release.assert_called_once()
    redis_client.close.assert_called_once()


def test_each_attempt_has_a_new_token(redis_client):
    with SnapshotLock():
        pass
    with SnapshotLock():
        pass
    tokens = [
        call.kwargs["token"]
        for call in redis_client.lock.return_value.acquire.call_args_list
    ]
    assert len(set(tokens)) == 2


def test_busy_lock_skips_without_provider(redis_client, monkeypatch):
    redis_client.lock.return_value.acquire.return_value = False
    collect = Mock(side_effect=AssertionError("Сбор запрещен"))
    monkeypatch.setattr("crypto.tasks.collect_market_snapshot", collect)
    result = collect_snapshot.apply(throw=True)
    assert result.state == "SUCCESS"
    assert result.get() == {
        "status": "skipped",
        "reason": "collection_in_progress",
    }
    collect.assert_not_called()
    redis_client.lock.return_value.release.assert_not_called()
    redis_client.close.assert_called_once()


def test_redis_failure_prevents_collection(redis_client, monkeypatch):
    redis_client.lock.return_value.acquire.side_effect = ConnectionError("Нет Redis")
    collect = Mock()
    monkeypatch.setattr("crypto.tasks.collect_market_snapshot", collect)
    result = collect_snapshot.apply(throw=False)
    assert result.state == "FAILURE"
    assert isinstance(result.result, SnapshotLockError)
    collect.assert_not_called()
    redis_client.close.assert_called_once()


def test_renewal_resets_ttl_and_stops(redis_client, settings):
    settings.CELERY_SNAPSHOT_LOCK_RENEW_INTERVAL = 0.01
    renewed = Event()
    redis_client.lock.return_value.extend.side_effect = lambda *a, **kw: renewed.set()
    with SnapshotLock() as lease:
        assert renewed.wait(3), "Продление не произошло"
        lease.ensure_owned()
    assert lease._thread is not None
    assert not lease._thread.is_alive()
    assert redis_client.lock.return_value.extend.call_args.args == (300,)
    assert redis_client.lock.return_value.extend.call_args.kwargs == {
        "replace_ttl": True,
    }


def test_failed_renewal_permanently_forbids_persistence(redis_client, settings):
    settings.CELERY_SNAPSHOT_LOCK_RENEW_INTERVAL = 0.01
    redis_client.lock.return_value.extend.side_effect = ConnectionError("Нет Redis")
    with SnapshotLock() as lease:
        assert lease._lost.wait(3), "Потеря владения не зарегистрирована"
        with pytest.raises(SnapshotLockError):
            lease.ensure_owned()
    assert lease._thread is not None
    assert not lease._thread.is_alive()


def test_owner_check_failure_forbids_persistence(redis_client):
    with SnapshotLock() as lease:
        redis_client.lock.return_value.owned.side_effect = ConnectionError("Нет Redis")
        with pytest.raises(SnapshotLockError):
            lease.ensure_owned()
        redis_client.lock.return_value.owned.side_effect = None
        with pytest.raises(SnapshotLockError):
            lease.ensure_owned()


def test_missing_lock_forbids_persistence():
    lease = SnapshotLock()
    lease.acquired = True

    with pytest.raises(SnapshotLockError, match="Владение блокировкой"):
        lease.ensure_owned()


def test_missing_lock_marks_cleanup_as_failed_and_closes_client(redis_client):
    lease = SnapshotLock()
    lease.acquired = True
    lease._client = redis_client

    assert lease._cleanup() is True
    redis_client.lock.return_value.release.assert_not_called()
    redis_client.close.assert_called_once()


def test_missing_lock_during_failure_preserves_original_error(
    redis_client, monkeypatch
):
    monkeypatch.setattr("crypto.snapshot_lock.Thread", Mock())
    error = requests.exceptions.Timeout("Таймаут")

    with pytest.raises(SnapshotLockError) as raised:
        with SnapshotLock() as lease:
            lease._lock = None
            raise error

    assert raised.value.__cause__ is error
    redis_client.close.assert_called_once()


def test_renewal_thread_uses_acquired_lock_argument(redis_client, monkeypatch):
    thread_factory = Mock()
    monkeypatch.setattr("crypto.snapshot_lock.Thread", thread_factory)
    stop = Mock()
    stop.wait.side_effect = [False, True]
    stop.is_set.return_value = True

    with SnapshotLock() as lease:
        lock = redis_client.lock.return_value
        parameters = thread_factory.call_args.kwargs
        lease._lock = None
        monkeypatch.setattr(lease, "_stop", stop)

        parameters["target"](*parameters["args"])

        lock.extend.assert_called_once_with(300, replace_ttl=True)
        assert not lease._lost.is_set()

    thread_factory.return_value.join.assert_called_once()
    redis_client.close.assert_called_once()


def test_release_precedes_retry(redis_client, monkeypatch):
    monkeypatch.setattr(
        "crypto.tasks.collect_market_snapshot",
        Mock(side_effect=requests.exceptions.Timeout("Таймаут")),
    )
    original_retry = collect_snapshot.retry

    def retry(*args, **kwargs):
        redis_client.lock.return_value.release.assert_called_once()
        redis_client.close.assert_called_once()
        return original_retry(*args, **kwargs)

    monkeypatch.setattr(collect_snapshot, "retry", retry)
    with pytest.raises(Retry) as raised:
        collect_snapshot.apply(throw=True)
    assert raised.value.when == 15


def test_failed_release_prevents_http_retry(redis_client, monkeypatch):
    redis_client.lock.return_value.release.side_effect = ConnectionError("Нет Redis")
    collect = Mock(side_effect=requests.exceptions.Timeout("Таймаут"))
    monkeypatch.setattr("crypto.tasks.collect_market_snapshot", collect)
    result = collect_snapshot.apply(throw=False)
    assert result.state == "FAILURE"
    assert isinstance(result.result, SnapshotLockError)
    collect.assert_called_once()
    redis_client.close.assert_called_once()


@pytest.mark.parametrize("failure", ["release", "close"])
def test_cleanup_failure_preserves_original_error(redis_client, failure):
    operation = (
        redis_client.lock.return_value.release
        if failure == "release"
        else redis_client.close
    )
    operation.side_effect = ConnectionError("Нет Redis")
    error = requests.exceptions.Timeout("Таймаут")
    with pytest.raises(SnapshotLockError) as raised:
        with SnapshotLock():
            raise error
    assert raised.value.__cause__ is error
    redis_client.close.assert_called_once()


def test_thread_start_failure_releases_lock(redis_client, monkeypatch):
    thread = Mock()
    thread.start.side_effect = RuntimeError("Поток не запустился")
    monkeypatch.setattr("crypto.snapshot_lock.Thread", Mock(return_value=thread))
    with pytest.raises(RuntimeError, match="Поток не запустился"):
        with SnapshotLock():
            pytest.fail("Сбор не должен начаться")
    redis_client.lock.return_value.release.assert_called_once()
    redis_client.close.assert_called_once()


def test_release_happens_after_renewal_thread_stops(redis_client, settings):
    settings.CELERY_SNAPSHOT_LOCK_RENEW_INTERVAL = 0.01
    with SnapshotLock() as lease:
        thread = lease._thread
        assert thread is not None
        redis_client.lock.return_value.release.side_effect = lambda: (
            pytest.fail("Поток еще работает") if thread.is_alive() else None
        )
    assert lease._thread is not None
    assert not lease._thread.is_alive()


def test_each_exhausted_attempt_releases_lock(redis_client, monkeypatch):
    collect = Mock(side_effect=requests.exceptions.Timeout("Таймаут"))
    monkeypatch.setattr("crypto.tasks.collect_market_snapshot", collect)
    result = collect_snapshot.apply(throw=False)
    assert result.state == "FAILURE"
    assert isinstance(result.result, requests.exceptions.Timeout)
    assert collect.call_count == 4
    assert redis_client.lock.return_value.acquire.call_count == 4
    assert redis_client.lock.return_value.release.call_count == 4
    assert redis_client.close.call_count == 4


def test_foreign_owner_is_not_silently_accepted(redis_client):
    redis_client.lock.return_value.owned.return_value = False
    redis_client.lock.return_value.release.side_effect = LockNotOwnedError("Чужой lock")
    with pytest.raises(SnapshotLockError):
        with SnapshotLock() as lease:
            lease.ensure_owned()
    redis_client.close.assert_called_once()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("lost_at", ["before", "after"])
def test_lost_ownership_rolls_back_snapshot(redis_client, monkeypatch, assets, lost_at):
    checks = [False] if lost_at == "before" else [True, False]
    redis_client.lock.return_value.owned.side_effect = checks

    def fetch(provider):
        assert not connection.in_atomic_block
        return assets

    monkeypatch.setattr("providers.CoinGeckoProvider._get_assets", fetch)
    result = collect_snapshot.apply(kwargs={"source": "coingecko"}, throw=False)
    assert result.state == "FAILURE"
    assert isinstance(result.result, SnapshotLockError)
    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()
    assert redis_client.lock.return_value.owned.call_count == len(checks)


@pytest.mark.django_db(transaction=True)
def test_release_failure_after_commit_does_not_repeat(
    redis_client, monkeypatch, assets
):
    fetch = Mock(return_value=assets)
    monkeypatch.setattr("providers.CoinGeckoProvider._get_assets", fetch)
    redis_client.lock.return_value.release.side_effect = ConnectionError("Нет Redis")
    result = collect_snapshot.apply(kwargs={"source": "coingecko"}, throw=True)
    assert result.state == "SUCCESS"
    assert result.get() == {"snapshot_id": Snapshot.objects.get().pk, "coins_count": 4}
    assert CoinPrice.objects.count() == 4
    fetch.assert_called_once()
