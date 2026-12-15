from unittest.mock import MagicMock, Mock

import pytest
from django.conf import settings
from django.urls import resolve

from crypto import health
from crypto.models import Snapshot

OK = {"postgresql": "ok", "redis": "ok", "celery_broker": "ok"}


@pytest.mark.django_db
def test_health_real_dependencies(client):
    assert resolve("/health/").func is health.health
    count = Snapshot.objects.count()
    for _ in range(7):
        response = client.get("/health/", HTTP_AUTHORIZATION="Bearer invalid")
        assert response.status_code == 200
        assert response.json() == {"status": "ok", "checks": OK}
        assert "no-store" in response["Cache-Control"]
    assert client.post("/health/").status_code == 405
    assert Snapshot.objects.count() == count


@pytest.mark.parametrize(
    "failed",
    [{"postgresql"}, {"redis"}, {"celery_broker"}, set(OK)],
)
def test_independent_failures(client, monkeypatch, failed):
    mocks = {}
    for key, name in zip(OK, ("check_postgresql", "check_redis", "check_broker")):
        error = RuntimeError("private-diagnostic") if key in failed else None
        mocks[key] = Mock(side_effect=error)
        monkeypatch.setattr(health, name, mocks[key])
    response = client.get("/health/")
    assert response.status_code == 503
    assert response.json() == {
        "status": "degraded",
        "checks": {key: "error" if key in failed else "ok" for key in OK},
    }
    for mock in mocks.values():
        mock.assert_called_once_with()


def test_cache_mismatch_and_limits(monkeypatch, client):
    cache = Mock()
    cache.get.return_value = "other"
    monkeypatch.setattr(health, "cache", cache)
    monkeypatch.setattr(health, "check_postgresql", Mock())
    factory = MagicMock()
    monkeypatch.setattr(health.celery_app, "connection_for_write", factory)
    for _ in range(2):
        response = client.get("/health/")
        assert response.status_code == 503
        assert response.json()["checks"] == {**OK, "redis": "error"}
    first, second = cache.set.call_args_list
    assert first.args[0] != second.args[0] and first.args[1] != second.args[1]
    assert first.args[0].startswith("health:") and first.kwargs["timeout"] == 10
    assert cache.get.call_args_list[0].args == (first.args[0],)
    options = settings.CACHES["default"]["OPTIONS"]
    assert isinstance(options, dict)
    assert options["SOCKET_CONNECT_TIMEOUT"] == 2 and options["SOCKET_TIMEOUT"] == 3
    assert factory.call_args.kwargs["connect_timeout"] == 2
    assert factory.call_args.kwargs["transport_options"] == {
        "socket_connect_timeout": 2,
        "socket_timeout": 2,
    }
    broker = factory.return_value.__enter__.return_value
    broker.ensure_connection.assert_called_with(max_retries=0, timeout=2)


def test_sql_limits_and_read_only(monkeypatch):
    connect = MagicMock()
    monkeypatch.setattr(health.psycopg2, "connect", connect)
    cursor = connect.return_value.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = (1,)
    health.check_postgresql()
    assert connect.call_args.kwargs["connect_timeout"] == 2
    assert [call.args[0] for call in cursor.execute.call_args_list] == [
        "SET LOCAL statement_timeout = 2000",
        "SELECT 1",
    ]
    connect.return_value.close.assert_called_once()
