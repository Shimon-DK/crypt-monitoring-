import json
import runpy
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from threading import Barrier, Thread
from unittest.mock import Mock

import pytest
from django.core.cache import cache, caches
from django.core.cache.backends.redis import RedisCache as BuiltinRedisCache
from django_redis.cache import RedisCache
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from rest_framework.test import APIClient
from rest_framework.throttling import SimpleRateThrottle
from rest_framework_simplejwt.tokens import AccessToken

from test_support.isolation import clear_test_cache

SETTINGS_FILE = Path(__file__).resolve().parents[1] / "config" / "settings.py"
pytestmark = pytest.mark.django_db


@pytest.fixture
def throttle_clock(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(SimpleRateThrottle, "timer", staticmethod(lambda: now[0]))
    return now


def jwt_client(user):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {AccessToken.for_user(user)}")
    return client


@pytest.mark.parametrize(
    "role, limit",
    [("anonymous", 5), ("user", 100), ("staff", 100), ("superuser", 1000)],
)
def test_exact_rate_limit_and_window_recovery(
    django_user_model, throttle_clock, role, limit
):
    client = APIClient()
    if role != "anonymous":
        user = django_user_model.objects.create_user(
            username=role,
            is_staff=role in {"staff", "superuser"},
            is_superuser=role == "superuser",
        )
        client = jwt_client(user)

    for _ in range(limit):
        assert client.get("/api/v1/").status_code == 200

    blocked = client.get("/api/v1/")
    assert blocked.status_code == 429
    assert blocked["Retry-After"] == "60"
    throttle_clock[0] += 59.99
    assert client.get("/api/v1/").status_code == 429
    throttle_clock[0] += 0.01
    assert client.get("/api/v1/").status_code == 200


@pytest.mark.parametrize(
    "role, limit", [("anonymous", 5), ("user", 100), ("superuser", 1000)]
)
def test_sliding_window_releases_only_expired_requests(
    django_user_model, throttle_clock, role, limit
):
    client = APIClient()
    if role != "anonymous":
        user = django_user_model.objects.create_user(
            username=role, is_superuser=role == "superuser"
        )
        client = jwt_client(user)
    start = throttle_clock[0]
    group = limit // 5
    for offset in (0, 10, 20, 30, 40):
        throttle_clock[0] = start + offset
        for _ in range(group):
            assert client.get("/api/v1/").status_code == 200

    for boundary in (60, 70):
        throttle_clock[0] = start + boundary - 0.01
        blocked = client.get("/api/v1/")
        assert blocked.status_code == 429
        assert blocked["Retry-After"] == "1"
        throttle_clock[0] = start + boundary
        for _ in range(group):
            assert client.get("/api/v1/").status_code == 200
        blocked = client.get("/api/v1/")
        assert blocked.status_code == 429
        assert blocked["Retry-After"] == "10"


@pytest.mark.parametrize("debug", [True, False])
def test_cache_set_failure_returns_safe_500(settings, monkeypatch, caplog, debug):
    settings.DEBUG = debug
    secret = "CRYPT11_CACHE_SET_SECRET"
    failing_set = Mock(side_effect=RedisConnectionError(secret))
    monkeypatch.setattr(cache, "set", failing_set)

    response = APIClient().get("/api/v1/")

    assert response.status_code == 500
    assert response.json() == {
        "error": "Внутренняя ошибка сервера.",
        "code": "internal_server_error",
    }
    failing_set.assert_called_once()
    assert secret not in response.content.decode()
    assert secret not in caplog.text


def test_concurrent_requests_allow_drf_race_then_enforce_stored_quota(
    monkeypatch, throttle_clock
):
    address = "192.0.2.45"
    key = "throttle_anon_" + address
    client = APIClient()
    for _ in range(4):
        assert client.get("/api/v1/", REMOTE_ADDR=address).status_code == 200

    workers = 8
    barrier = Barrier(workers)
    original_get = RedisCache.get

    def concurrent_get(self, cache_key, *args, **kwargs):
        history = original_get(self, cache_key, *args, **kwargs)
        if cache_key == key:
            barrier.wait(timeout=15)
        return history

    def request():
        try:
            return APIClient().get("/api/v1/", REMOTE_ADDR=address).status_code
        finally:
            caches.close_all()

    with monkeypatch.context() as concurrent_patch:
        concurrent_patch.setattr(RedisCache, "get", concurrent_get)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(request) for _ in range(workers)]
            statuses = [future.result(timeout=25) for future in futures]

    # Standard DRF uses non-atomic read/modify/write. Overshoot is permitted;
    # neither exactly one accepted request nor an atomic implementation is required.
    assert set(statuses) <= {200, 429}
    assert 1 <= statuses.count(200) <= workers
    assert len(cache.get(key)) == 5
    blocked = client.get("/api/v1/", REMOTE_ADDR=address)
    assert blocked.status_code == 429
    assert blocked["Retry-After"] == "60"
    throttle_clock[0] += 60
    assert client.get("/api/v1/", REMOTE_ADDR=address).status_code == 200


def test_anonymous_quota_is_shared_by_ip_across_clients_and_endpoints(throttle_clock):
    first, second = APIClient(), APIClient()
    for _ in range(3):
        assert first.get("/api/v1/", REMOTE_ADDR="192.0.2.1").status_code == 200
    for _ in range(2):
        assert (
            second.get("/api/v1/snapshots/", REMOTE_ADDR="192.0.2.1").status_code == 200
        )

    assert second.get("/api/v1/", REMOTE_ADDR="192.0.2.1").status_code == 429
    assert (
        second.get(
            "/api/v1/", REMOTE_ADDR="192.0.2.1", HTTP_X_FORWARDED_FOR="192.0.2.99"
        ).status_code
        == 429
    )
    assert second.get("/api/v1/", REMOTE_ADDR="192.0.2.2").status_code == 200


@pytest.mark.parametrize("is_superuser, limit", [(False, 100), (True, 1000)])
def test_user_quota_follows_id_across_tokens_and_ips(
    django_user_model, throttle_clock, is_superuser, limit
):
    user = django_user_model.objects.create_user(
        username="first", is_superuser=is_superuser, is_staff=is_superuser
    )
    first = jwt_client(user)
    for _ in range(limit):
        assert first.get("/api/v1/", REMOTE_ADDR="192.0.2.1").status_code == 200

    second = jwt_client(user)
    assert second.get("/api/v1/", REMOTE_ADDR="192.0.2.2").status_code == 429
    other = django_user_model.objects.create_user(
        username="second", is_superuser=is_superuser, is_staff=is_superuser
    )
    assert jwt_client(other).get("/api/v1/", REMOTE_ADDR="192.0.2.1").status_code == 200
    assert APIClient().get("/api/v1/", REMOTE_ADDR="192.0.2.1").status_code == 200


@pytest.mark.parametrize("path", ["/api/v1/token/", "/api/v1/token/refresh/"])
def test_jwt_endpoints_use_anonymous_ip_quota(throttle_clock, path):
    client = APIClient()
    for _ in range(5):
        assert client.get("/api/v1/").status_code == 200

    assert client.post(path, {}, format="json").status_code == 429


def test_cache_configuration_is_shared_and_independent_of_celery(
    settings_environment, monkeypatch
):
    monkeypatch.setenv("DJANGO_THROTTLE_CACHE_URL", "redis://127.0.0.1:6382/7")
    monkeypatch.setenv("CELERY_BROKER_URL", "redis://127.0.0.1:6380/0")
    monkeypatch.setenv("CELERY_RESULT_BACKEND", "redis://127.0.0.1:6381/1")

    configured = runpy.run_path(str(SETTINGS_FILE))
    configuration = configured["CACHES"]["default"]
    assert configuration["BACKEND"] == "django_redis.cache.RedisCache"
    assert configuration["LOCATION"] == "redis://127.0.0.1:6382/7"
    assert configuration["KEY_PREFIX"] == "crypt-monitoring:api"
    assert configured["CELERY_BROKER_URL"] == "redis://127.0.0.1:6380/0"
    assert configured["CELERY_RESULT_BACKEND"] == "redis://127.0.0.1:6381/1"

    monkeypatch.delenv("DJANGO_THROTTLE_CACHE_URL")
    configured = runpy.run_path(str(SETTINGS_FILE))
    assert configured["CACHES"]["default"]["LOCATION"] == "redis://127.0.0.1:6379/3"


def test_another_process_shares_throttle_history(
    settings, isolated_services, throttle_clock
):
    configuration = settings.CACHES["default"]
    isolated_services.validate_redis_url(configuration["LOCATION"], 3)
    client = APIClient()
    for _ in range(5):
        assert client.get("/api/v1/", REMOTE_ADDR="192.0.2.1").status_code == 200

    key = "throttle_anon_192.0.2.1"
    script = """
import json
import sys
from django.conf import settings
from django_redis.cache import RedisCache

settings.configure()
configuration = json.load(sys.stdin)
backend = RedisCache(configuration['LOCATION'], configuration)
key = 'throttle_anon_192.0.2.1'
history = backend.get(key)
print(len(history) if isinstance(history, list) else -1)
backend.delete(key)
"""
    # URL подтвержден runner; дочерний процесс не загружает настройки или .env.
    result = subprocess.run(
        [sys.executable, "-B", "-c", script],
        input=json.dumps(configuration),
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, "Проверка общего cache в другом процессе не прошла"
    assert result.stdout.strip() == "5"
    assert cache.get(key) is None
    assert client.get("/api/v1/", REMOTE_ADDR="192.0.2.1").status_code == 200


@pytest.mark.parametrize("database", [0, 1, 2])
def test_test_cache_cleanup_does_not_touch_celery_data(isolated_services, database):
    with Redis.from_url(isolated_services.redis_url(database)) as client:
        key = "crypt11-cache-separation-test"
        try:
            client.set(key, "preserved")
            clear_test_cache("default")
            assert client.get(key) == b"preserved"
        finally:
            client.delete(key)


def test_test_cache_cleanup_preserves_other_namespaces(settings, isolated_services):
    isolated_services.validate_settings()
    location = settings.CACHES["default"]["LOCATION"]
    with Redis.from_url(location) as client:
        key = "crypt13-owned-foreign-prefix"
        try:
            client.set(key, "preserved")
            cache.set("cleanup-probe", "removed")
            caches["analytics"].set("cleanup-probe", "analytics-preserved")
            clear_test_cache("default")
            assert cache.get("cleanup-probe") is None
            assert client.get(key) == b"preserved"
            assert caches["analytics"].get("cleanup-probe") == "analytics-preserved"
        finally:
            client.delete(key)


def test_existing_builtin_throttle_history_survives_backend_switch(
    settings, isolated_services, throttle_clock
):
    configuration = settings.CACHES["default"]
    isolated_services.validate_redis_url(configuration["LOCATION"], 3)
    previous = BuiltinRedisCache(
        configuration["LOCATION"],
        {
            **configuration,
            "OPTIONS": {"socket_connect_timeout": 2, "socket_timeout": 3},
        },
    )
    key = "throttle_anon_192.0.2.13"
    history = [throttle_clock[0]] * 5
    assert previous.make_key(key) == cache.make_key(key)
    try:
        previous.set(key, history, timeout=60)
        assert cache.get(key) == history
        assert APIClient().get("/api/v1/", REMOTE_ADDR="192.0.2.13").status_code == 429
        with Redis.from_url(configuration["LOCATION"]) as client:
            assert 0 < client.ttl(cache.make_key(key)) <= 60
        throttle_clock[0] += 60
        assert APIClient().get("/api/v1/", REMOTE_ADDR="192.0.2.13").status_code == 200
        # Обратная совместимость нужна при откате или смешанном запуске workers.
        assert previous.get(key) == [throttle_clock[0]]
    finally:
        cache.delete(key)


def test_analytics_cannot_change_throttle_history(settings, isolated_services):
    for alias, number in (("default", 3), ("analytics", 4)):
        isolated_services.validate_redis_url(settings.CACHES[alias]["LOCATION"], number)
    client = APIClient()
    for _ in range(5):
        assert client.get("/api/v1/", REMOTE_ADDR="192.0.2.14").status_code == 200
    key = "throttle_anon_192.0.2.14"
    caches["analytics"].set(key, [])
    assert len(cache.get(key)) == 5
    caches["analytics"].delete(key)
    assert client.get("/api/v1/", REMOTE_ADDR="192.0.2.14").status_code == 429


def test_sequential_quota_is_shared_between_two_drf_processes(isolated_services):
    def read_output(stream, target):
        for line in stream:
            target.put(line)

    configuration = {
        name: getattr(isolated_services, name)
        for name in ("nonce", "password", "ports", "network_id", "containers")
    }
    processes = []
    queues = []
    readers = []
    try:
        for _ in range(2):
            process = subprocess.Popen(
                [sys.executable, "-B", "-m", "test_support.throttle_probe"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            processes.append(process)
            assert process.stdin is not None and process.stdout is not None
            output: Queue[str] = Queue()
            queues.append(output)
            reader = Thread(
                target=read_output,
                args=(process.stdout, output),
                daemon=True,
            )
            readers.append(reader)
            reader.start()
            process.stdin.write(json.dumps(configuration) + "\n")
            process.stdin.flush()
        responses = []
        worker_pids: dict[int, int] = {}
        for index in (0, 1, 0, 1, 0, 1, 0):
            process = processes[index]
            assert process.stdin is not None
            process.stdin.write(json.dumps("192.0.2.15") + "\n")
            process.stdin.flush()
            result = json.loads(queues[index].get(timeout=30))
            # Windows .venv launcher может иметь отдельный PID от Python worker.
            if index in worker_pids:
                assert result["pid"] == worker_pids[index]
            else:
                worker_pids[index] = result["pid"]
            responses.append(result["status"])
        assert len(set(worker_pids.values())) == 2
        assert responses == [200, 200, 200, 200, 200, 429, 429]
        print(f"DRF workers: {worker_pids}; statuses: {responses}")
    finally:
        for process in processes:
            if process.stdin is not None:
                process.stdin.close()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
            if process.stdout is not None:
                process.stdout.close()
        for reader in readers:
            reader.join(timeout=5)
