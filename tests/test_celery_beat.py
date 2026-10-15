import runpy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from celery.beat import PersistentScheduler
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from config import celery_app
from crypto.tasks import collect_snapshot


SETTINGS_FILE = Path(__file__).resolve().parents[1] / "config" / "settings.py"


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    def reject_connection(*args, **kwargs):
        raise AssertionError("Сетевые подключения запрещены при проверке Beat")

    monkeypatch.setattr("socket.socket.connect", reject_connection)


@pytest.fixture
def settings_environment(monkeypatch):
    values = {
        "DJANGO_SECRET_KEY": "beat-config-test",
        "DJANGO_DEBUG": "False",
        "EXCHANGE_PROVIDER": "coingecko",
        "POSTGRES_DB": "unused",
        "POSTGRES_USER": "unused",
        "POSTGRES_PASSWORD": "unused",
        "POSTGRES_HOST": "127.0.0.1",
        "POSTGRES_PORT": "1",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args, **kwargs: False)


@pytest.mark.parametrize(
    "value, seconds",
    [(None, 1200), ("1200", 1200), ("60", 60), ("0.5", 0.5), (" 120 ", 120)],
)
def test_beat_interval_and_task_parameters(
    settings_environment, monkeypatch, value, seconds
):
    if value is None:
        monkeypatch.delenv("CELERY_SNAPSHOT_INTERVAL_SECONDS", raising=False)
    else:
        monkeypatch.setenv("CELERY_SNAPSHOT_INTERVAL_SECONDS", value)

    configured = runpy.run_path(str(SETTINGS_FILE))

    assert configured["CELERY_BEAT_SCHEDULER"] == "celery.beat:PersistentScheduler"
    assert configured["CELERY_BEAT_SCHEDULE"] == {
        "collect-snapshot": {
            "task": "crypto.tasks.collect_snapshot",
            "schedule": timedelta(seconds=seconds),
            "kwargs": {"source": "cmc", "top": 3},
        }
    }


@pytest.mark.parametrize(
    "value",
    ["0", "-1", "-0.5", "", " ", "abc", "nan", "inf", "-inf", "1e100", "1e-100"],
)
def test_invalid_interval_stops_configuration(
    settings_environment, monkeypatch, value
):
    monkeypatch.setenv("CELERY_SNAPSHOT_INTERVAL_SECONDS", value)

    with pytest.raises(ImproperlyConfigured, match="CELERY_SNAPSHOT_INTERVAL_SECONDS"):
        runpy.run_path(str(SETTINGS_FILE))


def test_django_beat_settings_are_loaded_into_celery():
    assert celery_app.conf.beat_schedule == settings.CELERY_BEAT_SCHEDULE
    assert celery_app.conf.beat_scheduler == "celery.beat:PersistentScheduler"
    assert "django_celery_beat" not in settings.INSTALLED_APPS


def test_persistent_scheduler_publishes_once_when_due(tmp_path, monkeypatch):
    now = datetime(2026, 10, 15, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(celery_app, "now", lambda: now)
    reject_run = Mock(side_effect=AssertionError("Реальный сбор запрещен"))
    monkeypatch.setattr(collect_snapshot, "run", reject_run)
    monkeypatch.setattr(collect_snapshot, "apply", reject_run)
    publish = Mock(return_value=SimpleNamespace(id="beat-test-task"))
    monkeypatch.setattr(collect_snapshot, "apply_async", publish)
    filename = str(tmp_path / "celerybeat-schedule")
    scheduler = PersistentScheduler(app=celery_app, schedule_filename=filename)
    try:
        producer = object()
        scheduler.producer = producer
        entry = scheduler.schedule["collect-snapshot"]
        assert entry.task == "crypto.tasks.collect_snapshot"
        assert entry.kwargs == {"source": "cmc", "top": 3}
        assert not entry.is_due().is_due
        entry.last_run_at = now - entry.schedule.run_every

        scheduler.tick()

        publish.assert_called_once()
        args, kwargs = publish.call_args.args
        assert not args
        assert kwargs == {"source": "cmc", "top": 3}
        assert publish.call_args.kwargs == {"producer": producer}
        reject_run.assert_not_called()
        assert scheduler.schedule["collect-snapshot"].total_run_count == 1

        scheduler.tick()

        assert publish.call_count == 1
    finally:
        scheduler.close()
