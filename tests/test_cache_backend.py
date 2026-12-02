"""Контракт двух backend aliases без подключения к рабочему Redis."""

import time
from unittest.mock import Mock

import pytest
from django.conf import settings
from django.core.cache.backends.redis import RedisSerializer
from django_redis.cache import RedisCache
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from test_support.isolation import docker


@pytest.mark.parametrize("alias, number", [("default", 3), ("analytics", 4)])
def test_cache_pool_receives_timeouts_and_database(alias, number):
    configuration = settings.CACHES[alias]
    backend = RedisCache(configuration["LOCATION"], configuration)
    # Создание клиента и pool не открывает сетевое соединение.
    client = backend.client.get_client(write=True)
    parameters = client.connection_pool.connection_kwargs
    assert parameters["db"] == number
    assert parameters["socket_connect_timeout"] == 2
    assert parameters["socket_timeout"] == 3


@pytest.mark.parametrize("alias", ["default", "analytics"])
@pytest.mark.parametrize("operation", ["get", "set"])
@pytest.mark.parametrize("error", [RedisConnectionError, RedisTimeoutError])
def test_only_analytics_ignores_network_failures(monkeypatch, alias, operation, error):
    configuration = settings.CACHES[alias]
    backend = RedisCache(configuration["LOCATION"], configuration)
    client = Mock(spec=Redis)
    getattr(client, operation).side_effect = error("synthetic Redis failure")
    monkeypatch.setattr(backend.client, "connect", Mock(return_value=client))
    arguments = ("test-key",) if operation == "get" else ("test-key", "value")
    if alias == "analytics":
        assert getattr(backend, operation)(*arguments) is None
    else:
        with pytest.raises(error):
            getattr(backend, operation)(*arguments)
    getattr(client, operation).assert_called_once()


@pytest.mark.parametrize("value", [[1_000_000.0] * 5, [], 7, True])
def test_throttle_serialization_is_compatible_in_both_directions(value):
    configuration = settings.CACHES["default"]
    backend = RedisCache(configuration["LOCATION"], configuration)
    previous = RedisSerializer()
    encoded = previous.dumps(value)
    wire = str(encoded).encode() if isinstance(encoded, int) else encoded
    assert backend.client.decode(wire) == value
    assert backend.client.encode(value) == encoded


@pytest.mark.parametrize("alias, number", [("default", 3), ("analytics", 4)])
def test_real_cache_values_prefix_ttl_and_database(isolated_services, alias, number):
    configuration = settings.CACHES[alias]
    location = configuration["LOCATION"]
    assert isinstance(location, str)
    isolated_services.validate_redis_url(location, number)
    backend = RedisCache(location, configuration)
    key = "crypt13-cache-integration"
    value = {"history": [1_000_000.0], "empty": []}
    physical_key = backend.make_key(key)
    assert physical_key == f"{configuration['KEY_PREFIX']}:1:{key}"
    try:
        assert backend.set(key, value, timeout=30)
        assert backend.get(key) == value
        with Redis.from_url(location) as client:
            assert client.exists(physical_key)
            assert 0 < client.pttl(physical_key) <= 30_000
        for database in range(5):
            if database != number:
                with Redis.from_url(isolated_services.redis_url(database)) as client:
                    assert not client.exists(physical_key)
        with Redis.from_url(location) as client:
            client.pexpire(physical_key, 1)
        # Ожидание ограничено; проверяем реальное истечение, без очистки DB.
        for _ in range(100):
            if backend.get(key) is None:
                break
            time.sleep(0.01)
        assert backend.get(key) is None
    finally:
        backend.delete(key)


def test_unavailable_owned_redis_preserves_alias_failure_policy(isolated_services):
    isolated_services.verify()
    container_id = isolated_services.containers["redis"]
    backends = {
        alias: RedisCache(configuration["LOCATION"], configuration)
        for alias, configuration in settings.CACHES.items()
    }
    # Приостанавливаем только подтвержденный временный Redis текущего runner.
    docker("pause", container_id)
    try:
        with pytest.raises(RedisTimeoutError):
            backends["default"].get("unavailable")
        assert backends["analytics"].get("unavailable") is None
        assert backends["analytics"].set("unavailable", "value") is None
        with pytest.raises(RedisTimeoutError):
            backends["default"].set("unavailable", "value")
    finally:
        docker("unpause", container_id)
