"""Проверки метрик без HTTP-серверов Prometheus и Grafana."""

import json
import runpy
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest
from django.db import connection
from django.db.utils import load_backend
from django.test import Client
from django.urls import path
from prometheus_client import REGISTRY
from redis import Redis
from redis.client import Pipeline
from requests.exceptions import Timeout

from crypto import analytics_cache, tasks
from crypto.models import Snapshot
from test_support.isolation import clear_test_cache

pytestmark = pytest.mark.django_db


def sample(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0


@pytest.fixture
def instrumented(monkeypatch, settings):
    monkeypatch.setenv("PROMETHEUS_ENABLED", "false")
    baseline = runpy.run_path("config/settings.py")["MIDDLEWARE"]
    monkeypatch.setenv("PROMETHEUS_ENABLED", "true")
    config = runpy.run_path("config/settings.py")
    assert "django_prometheus" in config["INSTALLED_APPS"]
    assert config["MIDDLEWARE"] == [
        "django_prometheus.middleware.PrometheusBeforeMiddleware",
        *baseline,
        "crypto.metrics.PrometheusAfterMiddleware",
    ]
    settings.PROMETHEUS_ENABLED = True
    settings.MIDDLEWARE = config["MIDDLEWARE"]
    return config


def test_http_observed_once_including_unhandled_error(instrumented, settings):
    def fail(request):
        raise RuntimeError("synthetic")

    routes = ModuleType("test_metrics_urls")
    routes.__dict__["urlpatterns"] = [
        *runpy.run_path("config/urls.py")["urlpatterns"],
        path("failure/", fail, name="failure"),
    ]
    settings.ROOT_URLCONF = routes
    client = Client(raise_request_exception=False)
    for _ in range(7):
        response = client.get("/metrics/", HTTP_AUTHORIZATION="Bearer invalid")
        assert response.status_code == 200
        assert (
            b"django_http_requests_total_by_view_transport_method_total"
            in response.content
        )
    for url, view, status in (
        ("/metrics/", "metrics", 200),
        ("/missing/", "<unnamed view>", 404),
        ("/failure/", "failure", 500),
    ):
        latency = "django_http_requests_latency_seconds_by_view_method_count"
        responses = "django_http_responses_total_by_status_total"
        before = sample(latency, view=view, method="GET")
        count = sample(responses, status=str(status))
        assert client.get(url).status_code == status
        assert sample(latency, view=view, method="GET") == before + 1
        assert sample(responses, status=str(status)) == count + 1


def test_instrumented_postgresql_counts_real_statement(instrumented):
    backend = instrumented["DATABASES"]["default"]["ENGINE"]
    assert backend == "django_prometheus.db.backends.postgresql"
    db = load_backend(backend).DatabaseWrapper(connection.settings_dict.copy())
    try:
        with db.cursor() as cursor:
            labels = {"alias": "default", "vendor": "postgresql"}
            before = sample("django_db_execute_total", **labels)
            cursor.execute("SELECT 17")
            assert cursor.fetchone() == (17,)
            assert sample("django_db_execute_total", **labels) == before + 1
    finally:
        db.close()


def lookups(prefix):
    return tuple(
        sample("crypto_cache_total", key_prefix=prefix, result=result)
        for result in ("miss", "hit")
    )


@pytest.mark.parametrize("detail", [False, True])
def test_one_lookup_without_extra_io(
    detail, settings, monkeypatch, django_assert_num_queries, client
):
    snapshot = Snapshot.objects.create()
    url = (
        f"/api/v1/snapshots/{snapshot.pk}/"
        if detail
        else "/api/v1/analytics/market-stats/"
    )
    prefix = "snapshot-detail:v1" if detail else "analytics"
    commands = []

    def spy(cls):
        original = cls.execute_command

        def execute(self, command, *args, **kwargs):
            commands.append(command)
            return original(self, command, *args, **kwargs)

        monkeypatch.setattr(cls, "execute_command", execute)

    spy(Redis)
    spy(Pipeline)

    def exercise(enabled):
        settings.PROMETHEUS_ENABLED = enabled
        clear_test_cache("analytics")
        commands.clear()
        miss, hit = lookups(prefix)
        with django_assert_num_queries(2 if detail else 4):
            cold = client.get(url)
        assert cold.status_code == 200
        assert lookups(prefix) == (miss + int(enabled), hit)
        with django_assert_num_queries(0):
            warm = client.get(url)
        assert warm.status_code == 200 and warm.content == cold.content
        assert lookups(prefix) == (miss + int(enabled), hit + int(enabled))
        assert commands
        return commands.copy()

    assert exercise(False) == exercise(True)


def test_detail_head_missing_revision_and_uncacheable(client, settings, monkeypatch):
    settings.PROMETHEUS_ENABLED = True
    url = f"/api/v1/snapshots/{Snapshot.objects.create().pk}/"
    prefix = "snapshot-detail:v1"
    miss, hit = lookups(prefix)
    assert client.get(url).status_code == 200
    assert client.head(url).status_code == 200
    assert lookups(prefix) == (miss + 1, hit + 1)
    assert client.get(url, HTTP_ACCEPT="text/html").status_code == 200
    assert client.get("/api/v1/snapshots/9999999/").status_code == 404
    assert lookups(prefix) == (miss + 1, hit + 1)
    monkeypatch.setattr(analytics_cache, "get_revision", lambda: None)
    response = client.get(url)
    assert response.status_code == 200 and "no-store" in response["Cache-Control"]
    assert lookups(prefix) == (miss + 2, hit + 1)


def test_analytics_race_counts_initial_miss_once(monkeypatch, settings):
    settings.PROMETHEUS_ENABLED = True
    winner = {"market_stats": {"count": 1}}
    read = Mock(side_effect=[("rev", None), ("rev", winner)])
    monkeypatch.setattr(analytics_cache, "read_analytics", read)
    monkeypatch.setattr(analytics_cache, "publish_analytics", Mock(return_value=False))
    miss, hit = lookups("analytics")
    assert analytics_cache.get_analytics() == winner
    assert lookups("analytics") == (miss + 1, hit)


def test_real_task_signals_skip_retry_and_other_tasks(monkeypatch, snapshot_lease):
    from crypto import celery_metrics

    metric = "crypto_collect_snapshot_duration_seconds"
    count, total = sample(metric + "_count"), sample(metric + "_sum")
    clock = Mock(side_effect=[1.0, 3.0, 5.0, 5.25, 6.0, 6.5])
    monkeypatch.setattr(celery_metrics, "monotonic", clock)
    snapshot_lease.acquired = False
    assert tasks.collect_snapshot.apply().get()["status"] == "skipped"
    assert tasks.diagnostic_task.apply().successful()
    assert sample(metric + "_count") == count
    snapshot_lease.acquired = True
    result = {"snapshot_id": 1, "coins_count": 1}
    collect = Mock(side_effect=[Timeout(), result, ValueError("synthetic")])
    monkeypatch.setattr(tasks, "collect_market_snapshot", collect)
    assert tasks.collect_snapshot.apply(throw=False).get() == result
    assert collect.call_count == 2
    assert sample(metric + "_count") == count + 1
    assert sample(metric + "_sum") == pytest.approx(total + 0.25)
    assert tasks.collect_snapshot.apply(throw=False).failed()
    assert sample(metric + "_count") == count + 2
    assert sample(metric + "_sum") == pytest.approx(total + 0.75)


def test_provisioned_dashboard_uses_exported_series():
    path = Path("docker/grafana/dashboards/crypto.json")
    dashboard = json.loads(path.read_text(encoding="utf-8"))
    assert dashboard["uid"] == "crypto"
    expected = [
        ("django_http_requests_total_by_view_transport_method_total",),
        ("django_http_requests_latency_seconds_by_view_method_bucket",) * 3,
        ("django_http_responses_total_by_status_total",),
        ("django_db_execute_total",),
        ("crypto_cache_total",),
        ("crypto_collect_snapshot_duration_seconds_count",),
        ("crypto_collect_snapshot_duration_seconds_sum",),
    ]
    for panel, names in zip(dashboard["panels"], expected, strict=True):
        for target, name in zip(panel["targets"], names, strict=True):
            assert target["datasource"]["uid"] == "prometheus"
            assert name in target["expr"]
