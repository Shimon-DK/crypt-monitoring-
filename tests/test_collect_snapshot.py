import json
from contextlib import ExitStack
from unittest.mock import Mock
from uuid import uuid4

import pytest
import requests
from django.db import DatabaseError, connection, transaction
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from rest_framework.test import APIClient

from crypto import analytics_cache, snapshot_lock, tasks
from crypto.models import CoinPrice, Snapshot
from crypto.snapshot_lock import SnapshotLock, SnapshotLockError
from crypto.snapshot_service import SnapshotSourceError, collect_market_snapshot
from crypto.tasks import collect_snapshot
from service import CryptoAnalysisService, NoDataForAnalysisError
from test_support.isolation import docker

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("snapshot_lease"),
]


@pytest.fixture(autouse=True)
def require_postgresql():
    assert connection.vendor == "postgresql"


@pytest.fixture(params=["service", "task"])
def collect(request):
    def execute(**kwargs):
        if request.param == "service":
            return collect_market_snapshot(**kwargs)
        return collect_snapshot.apply(kwargs=kwargs, throw=True).get()

    return execute


@pytest.fixture
def provider_assets(monkeypatch, assets):
    fetch = Mock(return_value=assets)
    for provider in ("CoinGeckoProvider", "CoinMarketCapProvider"):
        monkeypatch.setattr(f"crypto.snapshot_service.{provider}.get_assets", fetch)
    monkeypatch.setenv("COINMARKETCAP_API_KEY", "test-cmc-key")
    return fetch


@pytest.fixture
def analysis_calls(monkeypatch):
    original_run = CryptoAnalysisService.run
    selected_providers = []

    def record_analysis(self, top):
        assert not connection.in_atomic_block
        selected_providers.append((type(self.provider).__name__, top))
        return original_run(self, top)

    monkeypatch.setattr(CryptoAnalysisService, "run", record_analysis)
    return selected_providers


@pytest.mark.parametrize("source", ["cmc", "coingecko"])
@pytest.mark.parametrize("top", [1, 3, 10])
def test_collection_persists_all_coins_and_returns_json(
    collect, provider_assets, assets, analysis_calls, source, top
):
    result = collect(source=source, top=top)

    snapshot = Snapshot.objects.get()
    assert result == {"snapshot_id": snapshot.pk, "coins_count": len(assets)}
    assert json.loads(json.dumps(result, allow_nan=False)) == result
    assert type(result["snapshot_id"]) is int
    expected_provider = (
        "CoinMarketCapProvider" if source == "cmc" else "CoinGeckoProvider"
    )
    assert analysis_calls == [(expected_provider, top)]
    provider_assets.assert_called_once_with()
    assert list(
        CoinPrice.objects.order_by("id").values(
            "snapshot_id",
            "name",
            "symbol",
            "price",
            "change_24h",
            "total_volume",
            "market_cap",
        )
    ) == [
        {
            "snapshot_id": snapshot.pk,
            "name": asset.name,
            "symbol": asset.symbol,
            "price": asset.price,
            "change_24h": asset.change_24h,
            "total_volume": asset.total_volume,
            "market_cap": asset.market_cap,
        }
        for asset in assets
    ]


def test_default_source_and_top_are_preserved(collect, provider_assets, analysis_calls):
    collect()

    assert analysis_calls == [("CoinMarketCapProvider", 3)]


@pytest.mark.parametrize("top", [0, -1])
def test_invalid_top_preserves_analysis_validation(collect, provider_assets, top):
    with pytest.raises(ValueError, match="limit должен быть не меньше 1"):
        collect(source="coingecko", top=top)

    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()


@pytest.mark.parametrize("failure", ["empty", "network"])
def test_provider_failure_creates_no_rows(collect, provider_assets, failure):
    expected_error: type[Exception]
    if failure == "empty":
        provider_assets.return_value = []
        expected_error = NoDataForAnalysisError
    else:
        provider_assets.side_effect = requests.exceptions.RequestException("Нет связи")
        expected_error = requests.exceptions.RequestException

    with pytest.raises(expected_error):
        collect(source="coingecko")

    provider_assets.assert_called_once_with()
    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()


def test_partial_insert_failure_rolls_back_all_rows(
    collect, provider_assets, monkeypatch
):
    original_bulk_create = CoinPrice.objects.bulk_create

    def fail_after_first_insert(coins):
        original_bulk_create(coins[:1])
        raise DatabaseError("Ошибка после первой записи")

    monkeypatch.setattr(CoinPrice.objects, "bulk_create", fail_after_first_insert)

    with pytest.raises(DatabaseError):
        collect(source="coingecko")

    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()


def test_case_insensitive_duplicate_rolls_back_snapshot(
    collect, provider_assets, asset_factory
):
    provider_assets.return_value = [
        asset_factory(symbol="BTC"),
        asset_factory(symbol="btc"),
    ]

    with pytest.raises(DatabaseError):
        collect(source="coingecko")

    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()


@pytest.mark.parametrize("source", ["invalid", "coinmarketcap"])
def test_invalid_source_has_no_fallback(collect, provider_assets, source):
    with pytest.raises(SnapshotSourceError, match="source должен быть"):
        collect(source=source)

    provider_assets.assert_not_called()
    assert not Snapshot.objects.exists()


def test_missing_cmc_key_creates_no_snapshot(collect, provider_assets, monkeypatch):
    monkeypatch.delenv("COINMARKETCAP_API_KEY", raising=False)

    with pytest.raises(SnapshotSourceError, match="COINMARKETCAP_API_KEY"):
        collect()

    provider_assets.assert_not_called()
    assert not Snapshot.objects.exists()


def test_repeated_calls_create_independent_snapshots(collect, provider_assets, assets):
    first = collect(source="coingecko")
    second = collect(source="coingecko")

    assert first["snapshot_id"] != second["snapshot_id"]
    assert Snapshot.objects.count() == 2
    assert CoinPrice.objects.count() == 2 * len(assets)


def test_task_refresh_runs_after_commit_before_original_lock_release(
    provider_assets, monkeypatch
):
    leases = []

    def lock():
        lease = SnapshotLock()
        leases.append(lease)
        return lease

    build = analytics_cache.build_analytics
    observed = []

    def verify_committed(snapshot):
        assert snapshot is not None and not connection.in_atomic_block
        leases[0].ensure_owned()
        observer = connection.copy()
        try:
            with observer.cursor() as cursor:
                cursor.execute(
                    "SELECT id FROM crypto_snapshot WHERE id = %s", [snapshot.pk]
                )
                assert cursor.fetchone() == (snapshot.pk,)
        finally:
            observer.close()
        observed.append(snapshot.pk)
        return build(snapshot)

    monkeypatch.setattr(tasks, "SnapshotLock", lock)
    monkeypatch.setattr(analytics_cache, "build_analytics", verify_committed)
    result = collect_snapshot.apply(kwargs={"source": "coingecko"}, throw=True)
    assert result.state == "SUCCESS"
    assert observed == [result.get()["snapshot_id"]] and len(leases) == 1
    provider_assets.assert_called_once_with()


def test_refreshed_bundle_matches_http_and_hits_have_zero_sql(
    provider_assets, api_url, django_assert_num_queries
):
    result = collect_snapshot.apply(kwargs={"source": "coingecko"}, throw=True).get()
    revision, bundle = analytics_cache.read_analytics()
    assert revision is not None and bundle is not None
    assert result == {"snapshot_id": Snapshot.objects.get().pk, "coins_count": 4}
    backend = analytics_cache._connection()
    key = analytics_cache._key()
    ttl = backend.ttl(key)
    assert isinstance(ttl, int) and 4190 <= ttl <= 4200
    client = APIClient()
    for endpoint, metric in (
        ("market-stats", "market_stats"),
        ("top-movers", "top_movers"),
        ("volume-leaders", "volume_leaders"),
    ):
        with django_assert_num_queries(0):
            response = client.get(api_url(endpoint))
        assert response.status_code == 200 and response.json() == bundle[metric]
    provider_assets.assert_called_once_with()


def test_outer_transaction_defers_refresh_and_acquires_new_lock(
    provider_assets, monkeypatch
):
    leases = []

    def lock():
        lease = SnapshotLock()
        leases.append(lease)
        return lease

    refresh = Mock(wraps=tasks.refresh_analytics)
    monkeypatch.setattr(tasks, "SnapshotLock", lock)
    monkeypatch.setattr(tasks, "refresh_analytics", refresh)
    with transaction.atomic():
        result = collect_snapshot.apply(
            kwargs={"source": "coingecko"}, throw=True
        ).get()
        refresh.assert_not_called()
        assert len(leases) == 1
    assert len(leases) == 2
    refresh.assert_called_once_with(
        result["snapshot_id"], ensure_owned=leases[1].ensure_owned
    )
    assert analytics_cache.read_analytics()[1] is not None
    provider_assets.assert_called_once_with()


def test_outer_rollback_discards_refresh(provider_assets, monkeypatch):
    refresh = Mock()
    monkeypatch.setattr(tasks, "refresh_analytics", refresh)
    with pytest.raises(RuntimeError, match="rollback"):
        with transaction.atomic():
            collect_snapshot.apply(kwargs={"source": "coingecko"}, throw=True).get()
            refresh.assert_not_called()
            raise RuntimeError("rollback")
    refresh.assert_not_called()
    assert not Snapshot.objects.exists() and not CoinPrice.objects.exists()


def test_deferred_refresh_skips_busy_lock_without_repeating_collection(
    provider_assets, monkeypatch
):
    previous = analytics_cache.get_analytics()
    with ExitStack() as held:
        with transaction.atomic():
            collect_snapshot.apply(kwargs={"source": "coingecko"}, throw=True).get()
            competing = held.enter_context(SnapshotLock())
            assert competing.acquired
            monkeypatch.setattr(tasks, "SnapshotLock", SnapshotLock)
        competing.ensure_owned()
    assert analytics_cache.read_analytics()[1] == previous
    assert Snapshot.objects.count() == 1
    provider_assets.assert_called_once_with()


@pytest.mark.parametrize("phase", ["read", "publish"])
@pytest.mark.parametrize("error", [RedisConnectionError, RedisTimeoutError])
def test_redis_failure_after_commit_keeps_snapshot_and_previous_cache(
    provider_assets, monkeypatch, caplog, phase, error
):
    previous = analytics_cache.get_analytics()
    secret = "CRYPT13_REDIS_REFRESH_SECRET"
    client = analytics_cache._connection()
    register = client.register_script

    def fail_script(source):
        selected = (
            analytics_cache._READ if phase == "read" else analytics_cache._PUBLISH
        )
        if source == selected:
            return Mock(side_effect=error(secret))
        return register(source)

    retry = Mock(side_effect=AssertionError("Повтор сбора запрещен"))
    monkeypatch.setattr(collect_snapshot, "retry", retry)
    with monkeypatch.context() as fault:
        fault.setattr(client, "register_script", fail_script)
        fault.setattr(analytics_cache, "_connection", lambda: client)
        result = collect_snapshot.apply(kwargs={"source": "coingecko"}, throw=True)
    assert result.state == "SUCCESS"
    assert result.get()["snapshot_id"] == Snapshot.objects.get().pk
    assert CoinPrice.objects.count() == 4
    assert analytics_cache.read_analytics()[1] == previous
    provider_assets.assert_called_once_with()
    retry.assert_not_called()
    assert secret not in caplog.text
    assert any("аналитики" in record.message for record in caplog.records)


@pytest.mark.parametrize("lost_at", [3, 4])
def test_lease_loss_during_refresh_keeps_committed_snapshot(
    provider_assets, snapshot_lease, monkeypatch, lost_at
):
    previous = analytics_cache.get_analytics()
    calls = []

    def ensure_owned():
        calls.append(True)
        if len(calls) == lost_at:
            raise SnapshotLockError("lost")

    snapshot_lease.ensure_owned.side_effect = ensure_owned
    retry = Mock()
    monkeypatch.setattr(collect_snapshot, "retry", retry)
    result = collect_snapshot.apply(kwargs={"source": "coingecko"}, throw=True)
    assert result.state == "SUCCESS" and Snapshot.objects.count() == 1
    assert CoinPrice.objects.count() == 4
    assert len(calls) == lost_at
    assert analytics_cache.read_analytics()[1] == previous
    retry.assert_not_called()
    provider_assets.assert_called_once_with()


@pytest.mark.parametrize(
    "error", [DatabaseError, RuntimeError, requests.exceptions.Timeout]
)
def test_non_cache_errors_in_refresh_do_not_trigger_provider_retry(
    provider_assets, monkeypatch, error
):
    monkeypatch.setattr(
        analytics_cache, "build_analytics", Mock(side_effect=error("program error"))
    )
    retry = Mock(side_effect=AssertionError("Повтор провайдера запрещен"))
    monkeypatch.setattr(collect_snapshot, "retry", retry)
    result = collect_snapshot.apply(kwargs={"source": "coingecko"}, throw=False)
    assert result.state == "FAILURE" and isinstance(result.result, error)
    assert Snapshot.objects.count() == 1 and CoinPrice.objects.count() == 4
    provider_assets.assert_called_once_with()
    retry.assert_not_called()


def test_repeated_task_execution_refreshes_the_new_snapshot(provider_assets):
    first = collect_snapshot.apply(kwargs={"source": "coingecko"}, throw=True).get()
    previous = analytics_cache.read_analytics()[1]
    second = collect_snapshot.apply(kwargs={"source": "coingecko"}, throw=True).get()
    current = analytics_cache.read_analytics()[1]
    assert first["snapshot_id"] != second["snapshot_id"]
    assert current != previous
    assert current == analytics_cache.build_analytics(
        Snapshot.objects.get(pk=second["snapshot_id"])
    )
    assert provider_assets.call_count == 2 and Snapshot.objects.count() == 2


def test_owned_redis_outage_after_commit_keeps_task_successful(
    provider_assets, isolated_services, monkeypatch
):
    isolated_services.verify()
    container_id = isolated_services.containers["redis"]
    lock_key = "crypt13-outage-test:" + uuid4().hex
    monkeypatch.setattr(snapshot_lock, "LOCK_KEY", lock_key)
    previous = analytics_cache.get_analytics()
    build = analytics_cache.build_analytics

    def pause_after_calculation(snapshot):
        assert not connection.in_atomic_block
        data = build(snapshot)
        docker("pause", container_id)
        return data

    monkeypatch.setattr(tasks, "SnapshotLock", SnapshotLock)
    monkeypatch.setattr(analytics_cache, "build_analytics", pause_after_calculation)
    try:
        result = collect_snapshot.apply(kwargs={"source": "coingecko"}, throw=True)
        assert result.state == "SUCCESS"
        assert result.get()["snapshot_id"] == Snapshot.objects.get().pk
        assert CoinPrice.objects.count() == 4
    finally:
        docker("unpause", container_id)
        # Отказ release здесь ожидаем; удаляем только уникальный ключ этого теста.
        with Redis.from_url(isolated_services.redis_url(2)) as client:
            client.delete(lock_key)
    assert analytics_cache.read_analytics()[1] == previous
    provider_assets.assert_called_once_with()
