import os
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from celery import Celery
from celery.backends.redis import RedisBackend
from django.conf import settings
from kombu.transport.redis import Channel
from redis.exceptions import ConnectionError as RedisConnectionError

SETTINGS_FILE = Path(__file__).resolve().parents[1] / "config" / "settings.py"


@pytest.mark.parametrize(
    "broker, backend",
    [
        (None, None),
        ("redis://127.0.0.1:6380/2", None),
        (None, "redis://127.0.0.1:6381/3"),
        ("redis://127.0.0.1:6380/2", "redis://127.0.0.1:6381/3"),
    ],
)
def test_redis_urls_use_environment_or_local_defaults(
    settings_environment, monkeypatch, broker, backend
):
    for name, value in (
        ("CELERY_BROKER_URL", broker),
        ("CELERY_RESULT_BACKEND", backend),
    ):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)

    configured = runpy.run_path(str(SETTINGS_FILE))

    assert configured["CELERY_BROKER_URL"] == (broker or "redis://127.0.0.1:6379/0")
    assert configured["CELERY_RESULT_BACKEND"] == (
        backend or "redis://127.0.0.1:6379/1"
    )


def test_celery_loads_django_configuration():
    from config import celery_app

    assert celery_app.main == "config"
    assert celery_app.conf.broker_url == settings.CELERY_BROKER_URL
    assert celery_app.conf.result_backend == settings.CELERY_RESULT_BACKEND
    assert celery_app.conf.timezone == settings.TIME_ZONE
    assert celery_app.conf.accept_content == ["json"]
    assert celery_app.conf.task_serializer == "json"
    assert celery_app.conf.result_serializer == "json"


def test_worker_loader_discovers_diagnostic_task_without_connections():
    script = """
from unittest.mock import patch

with (
    patch('psycopg2.connect', side_effect=AssertionError('Подключение к БД запрещено')),
    patch('socket.socket.connect', side_effect=AssertionError('Сеть запрещена')),
):
    import django
    django.setup()
    from config import celery_app
    celery_app.loader.import_default_modules()
    assert 'crypto.tasks.diagnostic_task' in celery_app.tasks
"""
    environment = os.environ.copy()
    environment["DJANGO_SETTINGS_MODULE"] = "config.settings"
    environment["PYTHON_DOTENV_DISABLED"] = "1"
    result = subprocess.run(
        [sys.executable, "-B", "-c", script],
        cwd=SETTINGS_FILE.parents[1],
        env=environment,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert bool(result.returncode == 0), "Автопоиск задач не прошел проверку"


def test_diagnostic_task_returns_result_without_network_or_database(monkeypatch):
    from config import celery_app
    from crypto.tasks import diagnostic_task

    def reject_connection(*args, **kwargs):
        raise AssertionError("Сетевые подключения запрещены")

    monkeypatch.setattr("socket.socket.connect", reject_connection)

    result = diagnostic_task.apply(throw=True)

    assert diagnostic_task.app is celery_app
    assert result.successful()
    assert result.get() == "Диагностическая задача выполнена"


def test_redis_limits_reach_installed_backend_and_transport(monkeypatch):
    def reject_connection(*args, **kwargs):
        raise AssertionError("Сетевые подключения запрещены")

    monkeypatch.setattr("socket.socket.connect", reject_connection)
    monkeypatch.setattr("redis.Redis.ping", lambda self: True)
    monkeypatch.setattr("kombu.utils.functional.sleep", lambda seconds: None)
    app = Celery("redis-limits", fixups=[], set_as_current=False)
    app.config_from_object("django.conf:settings", namespace="CELERY")
    app.conf.update(
        broker_url="redis://127.0.0.1:1/0",
        result_backend="redis://127.0.0.1:1/1",
    )
    try:
        backend = app.backend
        assert isinstance(backend, RedisBackend)
        # celery-types не описывает параметры подключения RedisBackend.
        connparams: dict[str, object] = getattr(backend, "connparams")
        assert connparams["socket_connect_timeout"] == 2
        assert connparams["socket_timeout"] == 3
        assert connparams["retry_on_timeout"] is False
        assert backend.retry_policy["max_retries"] == 1
        assert backend.retry_policy["interval_start"] == 0.2
        assert backend.retry_policy["interval_step"] == 0
        assert backend.retry_policy["interval_max"] == 0.2
        assert app.conf.task_publish_retry_policy == backend.retry_policy
        assert app.conf.broker_connection_max_retries == 3
        failed_operation = Mock(side_effect=RedisConnectionError("Тестовый отказ"))
        with pytest.raises(RedisConnectionError):
            backend.ensure(failed_operation, ())
        assert failed_operation.call_count == 2

        with app.connection_for_write() as connection:
            assert connection.connect_timeout == 2
            assert connection._extract_failover_opts()["max_retries"] == 1
            channel = connection.default_channel
            assert isinstance(channel, Channel)
            parameters = channel.client.connection_pool.connection_kwargs
            assert parameters["socket_connect_timeout"] == 2
            assert parameters["socket_timeout"] == 3
            assert parameters["retry_on_timeout"] is False
            connection_class = channel.connection_class
            assert connection_class is not None
            redis_connection = connection_class(**parameters)
            assert redis_connection.retry._retries == 0
        backend_pool = backend.client.connection_pool
        redis_connection = backend_pool.connection_class(
            **backend_pool.connection_kwargs
        )
        assert redis_connection.retry._retries == 0
    finally:
        app.close()
