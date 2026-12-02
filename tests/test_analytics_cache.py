"""Cache-aside и протокол ревизий на собственных PostgreSQL/Redis runner."""

import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event, current_thread
from unittest.mock import Mock

import pytest
from django.core.cache import caches
from django.db import DatabaseError, connections
from django_redis.cache import RedisCache
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError
from rest_framework.test import APIClient

from crypto import analytics_cache as cache
from crypto import services, tasks
from crypto.models import CoinPrice, Snapshot
from crypto.serializers import CoinPriceSerializer, MarketStatsSerializer

pytestmark = pytest.mark.django_db
ENDPOINTS = (
    ("market-stats", "market_stats"),
    ("top-movers", "top_movers"),
    ("volume-leaders", "volume_leaders"),
)
TIMESTAMP = datetime(2026, 10, 9, tzinfo=UTC)


@pytest.fixture
def redis_client(isolated_services, settings):
    location = settings.CACHES["analytics"]["LOCATION"]
    isolated_services.validate_redis_url(location, 4)
    with Redis.from_url(location) as client:
        yield client


@pytest.fixture
def state_key():
    return caches["analytics"].make_key(cache.STATE_KEY)


@pytest.fixture
def snapshots():
    old = Snapshot.objects.create(created_at=TIMESTAMP)
    latest = Snapshot.objects.create(created_at=TIMESTAMP + timedelta(hours=1))
    for snapshot, count in ((old, 1), (latest, 15)):
        CoinPrice.objects.bulk_create(
            [
                CoinPrice(
                    snapshot=snapshot,
                    name=f"Coin {index}",
                    symbol=f"COIN{index}",
                    price=float(index),
                    change_24h=float(index // 2 - 4),
                    total_volume=float(index // 3),
                    market_cap=float(index * 100),
                )
                for index in range(count)
            ]
        )
    return old, latest


def expected_analytics():
    return {
        "market_stats": MarketStatsSerializer(services.get_market_stats()).data,
        "top_movers": CoinPriceSerializer(services.list_top_movers(), many=True).data,
        "volume_leaders": CoinPriceSerializer(
            services.list_volume_leaders(), many=True
        ).data,
    }


@pytest.mark.parametrize("endpoint, metric", ENDPOINTS)
def test_miss_then_hit_has_identical_json_and_zero_sql(
    api_url, snapshots, endpoint, metric, django_assert_num_queries
):
    expected = expected_analytics()[metric]
    client = APIClient()  # Без JWT, session cookie и принудительной аутентификации.
    with django_assert_num_queries(4):
        miss = client.get(api_url(endpoint))
    assert miss.status_code == 200 and miss.json() == expected
    # В окружении не запускаются фоновые Beat/Celery; считаем SQL этого запроса.
    with django_assert_num_queries(0):
        hit = client.get(api_url(endpoint))
    assert hit.status_code == 200 and hit.json() == expected
    assert hit.content == miss.content


@pytest.mark.parametrize("endpoint, metric", ENDPOINTS)
def test_no_snapshots_are_cached_without_queries_on_hit(
    api_url, endpoint, metric, django_assert_num_queries
):
    expected = (
        {name: None for name in services.MarketStats.__annotations__}
        if metric == "market_stats"
        else []
    )
    client = APIClient()
    with django_assert_num_queries(1):
        response = client.get(api_url(endpoint))
    assert response.json() == expected
    with django_assert_num_queries(0):
        assert client.get(api_url(endpoint)).json() == expected


def test_complete_serialized_bundle_and_hard_ttl(snapshots, redis_client, state_key):
    expected = expected_analytics()
    assert cache.get_analytics() == expected
    backend: RedisCache = caches["analytics"]
    state = backend.get(cache.STATE_KEY)
    assert set(state) == {"revision", "rank", "data"}
    assert state["data"] == expected
    assert redis_client.type(state_key) == b"string"
    assert 4190 <= redis_client.ttl(state_key) <= 4200
    redis_client.expire(state_key, 100)
    assert cache.get_analytics() == expected
    assert redis_client.ttl(state_key) <= 100  # Hit не продлевает срок жизни.


def test_real_redis_cli_key_and_ttl(snapshots, isolated_services, state_key, api_url):
    response = APIClient().get(api_url("top-movers"))
    assert response.status_code == 200 and response.json()
    isolated_services.verify()
    result = subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            "--env",
            "REDISCLI_AUTH",
            isolated_services.containers["redis"],
            "redis-cli",
            "--no-auth-warning",
            "-n",
            "4",
        ],
        input=f"ECHO Redis_DB_4\nKEYS *\nTYPE {state_key}\nTTL {state_key}\n",
        env={**os.environ, "REDISCLI_AUTH": isolated_services.password},
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0
    output = result.stdout.splitlines()
    assert output[:3] == ["Redis_DB_4", state_key, "string"]
    assert 4190 <= int(output[-1]) <= 4200
    print("redis-cli -n 4:")
    print(result.stdout, end="")


def test_expiry_rebuilds_and_does_not_resurrect_old_revision(
    snapshots, redis_client, state_key
):
    old, latest = snapshots
    cache.get_analytics()
    revision, _ = cache.read_analytics()
    assert revision is not None
    old_data = cache.build_analytics(old)
    redis_client.pexpire(state_key, 1)
    for _ in range(100):
        if not redis_client.exists(state_key):
            break
        time.sleep(0.01)
    assert not redis_client.exists(state_key)
    assert not cache.publish_analytics(revision=revision, snapshot=old, data=old_data)
    assert not redis_client.exists(state_key)
    expected = cache.build_analytics(latest)
    assert cache.get_analytics() == expected
    new_revision, _ = cache.read_analytics()
    assert new_revision != revision


def test_lost_redis_state_recovers(snapshots, redis_client, state_key):
    expected = cache.get_analytics()
    revision, _ = cache.read_analytics()
    # Удаляем только ключ этого протокола в собственном Redis, без FLUSHDB.
    redis_client.delete(state_key)
    assert cache.get_analytics() == expected
    new_revision, _ = cache.read_analytics()
    assert new_revision != revision
    assert revision is not None
    assert not cache.publish_analytics(
        revision=revision,
        snapshot=snapshots[0],
        data=cache.build_analytics(snapshots[0]),
    )


def test_coordinated_upgrade_ignores_legacy_hash_without_deleting_it(
    snapshots, redis_client, django_assert_num_queries
):
    backend = caches["analytics"]
    old_key = backend.make_key("v1:state")
    redis_client.hset(
        old_key,
        mapping={
            "revision": "old-version",
            "rank": "legacy",
            "payload": json.dumps(cache.build_analytics(snapshots[0])),
        },
    )
    redis_client.expire(old_key, 4200)
    preserved = redis_client.dump(old_key)
    with django_assert_num_queries(4):
        expected = cache.get_analytics()
    assert expected == cache.build_analytics(snapshots[1])
    with django_assert_num_queries(0):
        assert cache.get_analytics() == expected
    assert redis_client.dump(old_key) == preserved


def test_cache_api_serializes_and_reads_published_bundle(snapshots, monkeypatch):
    backend = caches["analytics"]
    set_value, get_value = Mock(wraps=backend.set), Mock(wraps=backend.get)
    monkeypatch.setattr(backend, "set", set_value)
    monkeypatch.setattr(backend, "get", get_value)
    expected = cache.get_analytics()
    key, state = set_value.call_args.args
    assert key == cache.STATE_KEY and state["data"] == expected
    assert set_value.call_args.kwargs["timeout"] == 4200
    assert cache.get_analytics() == expected
    assert get_value.call_args.args == (cache.STATE_KEY,)


def test_failed_cache_write_does_not_replace_published_bundle(snapshots, monkeypatch):
    expected = cache.get_analytics()
    revision, _ = cache.read_analytics()
    assert revision is not None
    newer = Snapshot.objects.create(created_at=TIMESTAMP + timedelta(days=1))
    failed_write = Mock(return_value=None)
    monkeypatch.setattr(caches["analytics"], "set", failed_write)
    assert not cache.publish_analytics(
        revision=revision,
        snapshot=newer,
        data=cache.build_analytics(newer),
    )
    failed_write.assert_called_once()
    assert cache.read_analytics()[1] == expected


@pytest.mark.parametrize("operation", ["get", "set"])
@pytest.mark.parametrize("error", [RedisConnectionError, RedisTimeoutError])
def test_cache_api_failure_falls_back_to_postgresql(
    api_url, snapshots, monkeypatch, operation, error
):
    expected = expected_analytics()["market_stats"]
    backend: RedisCache = caches["analytics"]
    client = backend.client.get_client(write=True)
    monkeypatch.setattr(client, operation, Mock(side_effect=error("owned failure")))
    response = APIClient().get(api_url("market-stats"))
    assert response.status_code == 200 and response.json() == expected


def test_late_old_result_cannot_overwrite_new_snapshot(snapshots):
    old, latest = snapshots
    revision, _ = cache.read_analytics()
    assert revision is not None
    old_data, new_data = cache.build_analytics(old), cache.build_analytics(latest)
    assert cache.publish_analytics(revision=revision, snapshot=latest, data=new_data)
    assert not cache.publish_analytics(revision=revision, snapshot=old, data=old_data)
    assert cache.get_analytics() == new_data


def test_order_uses_timestamp_before_id_and_exact_bigint(snapshots):
    _, latest = snapshots
    backdated = Snapshot.objects.create(created_at=TIMESTAMP - timedelta(days=1))
    revision, _ = cache.read_analytics()
    assert revision is not None
    expected = cache.build_analytics(latest)
    assert cache.publish_analytics(revision=revision, snapshot=latest, data=expected)
    assert not cache.publish_analytics(
        revision=revision, snapshot=backdated, data=cache.build_analytics(backdated)
    )
    assert cache.get_analytics() == expected
    # Соседние bigint выше диапазона точных чисел Lua тоже различаются.
    cache.invalidate_analytics()
    revision, _ = cache.read_analytics()
    assert revision is not None
    high = Snapshot(id=2**53 + 1, created_at=TIMESTAMP)
    low = Snapshot(id=2**53, created_at=TIMESTAMP)
    assert cache.publish_analytics(revision=revision, snapshot=high, data=expected)
    assert not cache.publish_analytics(revision=revision, snapshot=low, data=expected)


def test_invalidation_fences_old_calculations_and_allows_lower_rank(snapshots):
    old, latest = snapshots
    revision, _ = cache.read_analytics()
    assert revision is not None
    data = cache.build_analytics(latest)
    assert cache.invalidate_analytics()
    assert not cache.publish_analytics(revision=revision, snapshot=latest, data=data)
    new_revision, cached = cache.read_analytics()
    assert new_revision is not None and new_revision != revision and cached is None
    # После удаления/изменения даты в будущем Admin актуальный rank может уменьшиться.
    assert cache.publish_analytics(
        revision=new_revision, snapshot=old, data=cache.build_analytics(old)
    )


@pytest.mark.parametrize("error", [RedisConnectionError, RedisTimeoutError])
@pytest.mark.parametrize("phase", ["read", "publish"])
def test_network_failure_falls_back_without_affecting_throttling(
    api_url, snapshots, monkeypatch, error, phase
):
    expected = expected_analytics()["market_stats"]
    if phase == "read":
        backend: RedisCache = caches["analytics"]
        connection = backend.client.get_client(write=True)
        for operation in ("get", "set"):
            monkeypatch.setattr(
                connection, operation, Mock(side_effect=error("test only"))
            )
    else:
        monkeypatch.setattr(cache, "_connection", Mock(side_effect=error("test only")))
    client = APIClient()
    for _ in range(5):
        response = client.get(api_url("market-stats"))
        assert response.status_code == 200 and response.json() == expected
    assert client.get(api_url("market-stats")).status_code == 429
    if phase == "read":
        assert not cache.invalidate_analytics()


@pytest.mark.parametrize("error", [DatabaseError, RuntimeError, ResponseError])
def test_database_application_and_script_errors_are_not_hidden(monkeypatch, error):
    if error is ResponseError:
        monkeypatch.setattr(cache, "_connection", Mock(side_effect=error("test only")))
    else:
        monkeypatch.setattr(
            cache, "build_analytics", Mock(side_effect=error("test only"))
        )
    with pytest.raises(error):
        cache.get_analytics()


@pytest.mark.django_db(transaction=True)
def test_concurrent_misses_compute_one_snapshot_without_partial_publication(
    snapshots, monkeypatch
):
    expected = expected_analytics()
    barrier = Barrier(4)
    build = cache.build_analytics

    def concurrent_build(snapshot):
        barrier.wait(timeout=15)
        return build(snapshot)

    monkeypatch.setattr(cache, "build_analytics", concurrent_build)

    def request():
        try:
            return cache.get_analytics()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: request(), range(4)))
    assert all(result == expected for result in results)
    assert cache.read_analytics()[1] == expected


def test_publication_is_atomic_for_readers(snapshots, redis_client, monkeypatch):
    old, latest = snapshots
    revision, _ = cache.read_analytics()
    assert revision is not None
    first = {metric: "first" for _, metric in ENDPOINTS}
    second = {metric: "second" for _, metric in ENDPOINTS}
    assert cache.publish_analytics(revision=revision, snapshot=old, data=first)
    ready = Barrier(5)
    staged, observed = Barrier(5), Barrier(5)
    published = Event()
    commands = []
    make_pipeline = redis_client.pipeline
    backend = caches["analytics"]
    set_value = backend.set

    def stage_before_publication(key, value, **kwargs):
        result = set_value(key, value, **kwargs)
        assert backend.get(key)["data"] == first
        staged.wait(timeout=10)
        observed.wait(timeout=10)
        return result

    monkeypatch.setattr(backend, "set", stage_before_publication)

    def track_publication(*args, **kwargs):
        pipeline = make_pipeline(*args, **kwargs)
        execute = pipeline.execute

        def execute_once(*args, **kwargs):
            assert pipeline.watching and pipeline.explicit_transaction
            commands.extend(pipeline.command_stack)
            return execute(*args, **kwargs)

        monkeypatch.setattr(pipeline, "execute", execute_once)
        return pipeline

    monkeypatch.setattr(cache, "_connection", lambda: redis_client)
    monkeypatch.setattr(redis_client, "pipeline", track_publication)

    def reader():
        assert cache.read_analytics()[1] == first
        ready.wait(timeout=10)
        staged.wait(timeout=10)
        assert cache.read_analytics()[1] == first
        observed.wait(timeout=10)
        assert published.wait(timeout=10)
        assert cache.read_analytics()[1] == second

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(reader) for _ in range(4)]
        try:
            ready.wait(timeout=10)
            assert cache.publish_analytics(
                revision=revision, snapshot=latest, data=second
            )
        finally:
            published.set()
        for future in futures:
            future.result(timeout=15)
    assert len(commands) == 1
    command, options = commands[0]
    assert command[:2] == ("SET", cache._key())
    assert command[-2:] == ("PX", 4_200_000)
    assert backend.get(cache.STATE_KEY)["data"] == second
    assert cache.read_analytics()[1] == second


def test_cache_key_does_not_appear_in_other_databases(
    snapshots, isolated_services, redis_client, state_key
):
    cache.get_analytics()
    assert redis_client.exists(state_key)
    assert state_key == "crypt-monitoring:analytics:1:v2:state"
    for number in range(4):
        with Redis.from_url(isolated_services.redis_url(number)) as client:
            assert not client.exists(state_key)


@pytest.mark.parametrize("endpoint, metric", ENDPOINTS)
def test_permissions_and_methods_still_run_on_hit(api_url, snapshots, endpoint, metric):
    cache.get_analytics()
    client = APIClient()
    assert client.get(api_url(endpoint)).status_code == 200
    client.credentials(HTTP_AUTHORIZATION="Bearer invalid-token")
    assert client.get(api_url(endpoint)).status_code == 401
    client.credentials()
    assert client.post(api_url(endpoint), {}, format="json").status_code == 405


def test_missing_refresh_stays_bounded_by_expiry(snapshots, redis_client, state_key):
    previous = cache.get_analytics()
    Snapshot.objects.create(created_at=TIMESTAMP + timedelta(days=1))
    # Без будущего Celery/Admin refresh действует согласованный контракт TTL.
    assert cache.get_analytics() == previous
    redis_client.delete(state_key)
    fresh = cache.get_analytics()
    assert fresh != previous and fresh["top_movers"] == []


def test_partial_bundle_is_rejected(snapshots):
    expected = cache.get_analytics()
    revision, _ = cache.read_analytics()
    assert revision is not None
    with pytest.raises(ValueError, match="полный набор"):
        cache.publish_analytics(
            revision=revision, snapshot=snapshots[1], data={"market_stats": {}}
        )
    assert cache.read_analytics()[1] == expected


@pytest.mark.parametrize("competitor", ["publish", "invalidate", "expire"])
@pytest.mark.django_db(transaction=True)
def test_write_after_check_cannot_replace_competing_update(
    snapshots, monkeypatch, competitor
):
    old, latest = snapshots
    revision, _ = cache.read_analytics()
    assert revision is not None
    first = cache.build_analytics(old)
    assert cache.publish_analytics(revision=revision, snapshot=old, data=first)
    checked, resume = Event(), Event()
    main_thread = current_thread()
    backend = caches["analytics"]
    set_value = RedisCache.set

    def pause_write(self, *args, **kwargs):
        if current_thread() is not main_thread:
            checked.set()
            assert resume.wait(timeout=15)
        return set_value(self, *args, **kwargs)

    monkeypatch.setattr(RedisCache, "set", pause_write)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            cache.publish_analytics,
            revision=revision,
            snapshot=latest,
            data=cache.build_analytics(latest),
        )
        try:
            assert checked.wait(timeout=10)
            if competitor == "publish":
                newer = Snapshot.objects.create(
                    created_at=TIMESTAMP + timedelta(days=2)
                )
                assert cache.publish_analytics(
                    revision=revision, snapshot=newer, data=cache.build_analytics(newer)
                )
            elif competitor == "invalidate":
                assert cache.invalidate_analytics()
            else:
                backend.delete(cache.STATE_KEY)
                cache.get_revision()
            winner = cache.read_analytics()
        finally:
            resume.set()
        assert future.result(timeout=15) is False
    assert cache.read_analytics() == winner


@pytest.mark.django_db(transaction=True)
def test_slow_old_miss_returns_winner_without_overwriting_it(snapshots, monkeypatch):
    selected = Event()
    resume = Event()
    previous = snapshots[1]
    build = cache.build_analytics

    def delayed_build(snapshot):
        if snapshot is not None and snapshot.pk == previous.pk:
            selected.set()
            assert resume.wait(timeout=15)
        return build(snapshot)

    def slow_request():
        try:
            return cache.get_analytics()
        finally:
            connections.close_all()

    monkeypatch.setattr(cache, "build_analytics", delayed_build)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(slow_request)
        try:
            assert selected.wait(timeout=10)
            newer = Snapshot.objects.create(created_at=TIMESTAMP + timedelta(days=1))
            expected = build(newer)
            assert cache.get_analytics() == expected
        finally:
            resume.set()
        assert future.result(timeout=15) == expected
    assert cache.read_analytics()[1] == expected


def test_refresh_a_then_b_and_late_a_preserves_b(snapshots, redis_client, state_key):
    old, latest = snapshots
    # Временно A является последним по created_at, несмотря на меньший id.
    latest.created_at = TIMESTAMP - timedelta(days=1)
    latest.save(update_fields=["created_at"])
    assert cache.refresh_analytics(old.pk, ensure_owned=Mock())
    first = cache.read_analytics()[1]
    latest.created_at = TIMESTAMP + timedelta(days=1)
    latest.save(update_fields=["created_at"])
    assert cache.refresh_analytics(latest.pk, ensure_owned=Mock())
    expected = cache.build_analytics(latest)
    assert cache.read_analytics()[1] == expected and expected != first
    redis_client.expire(state_key, 100)
    assert not cache.refresh_analytics(old.pk, ensure_owned=Mock())
    assert not cache.refresh_analytics(latest.pk, ensure_owned=Mock())
    assert cache.read_analytics()[1] == expected
    assert redis_client.ttl(state_key) <= 100


def test_cold_refresh_rejects_snapshot_older_than_postgresql_latest(snapshots):
    old, latest = snapshots
    assert not cache.refresh_analytics(old.pk, ensure_owned=Mock())
    assert cache.read_analytics()[1] is None
    assert cache.refresh_analytics(latest.pk, ensure_owned=Mock())
    assert cache.read_analytics()[1] == cache.build_analytics(latest)


@pytest.mark.parametrize("exists", [False, True])
def test_refresh_missing_or_empty_snapshot(exists):
    snapshot = Snapshot.objects.create() if exists else None
    guard = Mock()
    published = cache.refresh_analytics(
        snapshot.pk if snapshot else -1, ensure_owned=guard
    )
    assert published is exists
    if exists:
        assert cache.read_analytics()[1] == cache.build_analytics(snapshot)
        assert guard.call_count == 2
    else:
        assert cache.read_analytics()[1] is None
        guard.assert_called_once_with()


def test_expiry_during_refresh_does_not_restore_stale_revision(
    snapshots, redis_client, state_key, monkeypatch
):
    build = cache.build_analytics

    def expire_during_build(snapshot):
        data = build(snapshot)
        redis_client.delete(state_key)
        return data

    monkeypatch.setattr(cache, "build_analytics", expire_during_build)
    assert not cache.refresh_analytics(snapshots[1].pk, ensure_owned=Mock())
    assert not redis_client.exists(state_key)


def test_refresh_recovers_after_redis_state_loss(snapshots, redis_client, state_key):
    cache.get_analytics()
    revision, _ = cache.read_analytics()
    redis_client.delete(state_key)
    assert cache.refresh_analytics(snapshots[1].pk, ensure_owned=Mock())
    new_revision, data = cache.read_analytics()
    assert revision != new_revision and data == cache.build_analytics(snapshots[1])


@pytest.mark.django_db(transaction=True)
def test_http_miss_and_refresh_compete_without_old_overwrite(
    snapshots, monkeypatch, assets, api_url
):
    old_latest = snapshots[1]
    selected, resume = Event(), Event()
    build = cache.build_analytics
    provider = Mock(return_value=assets)
    monkeypatch.setattr(
        "crypto.snapshot_service.CoinGeckoProvider.get_assets", provider
    )

    def slow_build(snapshot):
        if snapshot is not None and snapshot.pk == old_latest.pk:
            selected.set()
            assert resume.wait(timeout=15)
        return build(snapshot)

    def request():
        try:
            response = APIClient().get(api_url("market-stats"))
            assert response.status_code == 200
            return response.json()
        finally:
            connections.close_all()

    monkeypatch.setattr(cache, "build_analytics", slow_build)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(request)
        try:
            assert selected.wait(timeout=10)
            saved = tasks.collect_snapshot.apply(
                kwargs={"source": "coingecko"}, throw=True
            ).get()
            newer = Snapshot.objects.get(pk=saved["snapshot_id"])
            expected = build(newer)
            assert cache.read_analytics()[1] == expected
            provider.assert_called_once_with()
        finally:
            resume.set()
        result = future.result(timeout=15)
    assert result == expected["market_stats"]
    assert cache.read_analytics()[1] == expected
