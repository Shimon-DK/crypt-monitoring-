"""Временные сервисы Docker и запрет неподтвержденных подключений."""

import json
import os
import secrets
import socket
import subprocess
import time
from contextlib import contextmanager
from unittest.mock import patch
from uuid import uuid4

import psycopg2
from psycopg2.extensions import make_dsn, parse_dsn

_active_environment = None
LABEL = "crypt-monitoring.test-run"


class IsolationError(RuntimeError):
    """Подключение запрещено без подтвержденной временной среды."""


def require_environment():
    if _active_environment is None:
        raise IsolationError("Требуется запуск через tools/run_isolated_tests.py.")
    return _active_environment


def clear_test_cache(alias: str) -> None:
    """Удаляет только ключи alias в подтвержденном временном Redis."""
    from django.core.cache import caches
    from django_redis.cache import RedisCache

    if alias not in {"default", "analytics"}:
        raise IsolationError("Очистка неизвестного cache alias запрещена.")
    require_environment().validate_settings()
    backend: RedisCache = caches[alias]
    backend.delete_pattern("*")


def docker(*arguments):
    result = subprocess.run(
        ["docker", *arguments],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode:
        # Вывод Docker может содержать значения переменных окружения.
        raise IsolationError("Операция Docker не завершилась успешно.")
    return result.stdout.strip()


class TemporaryServices:
    """Владеет только ресурсами, созданными этим экземпляром runner."""

    def __init__(self, *, internal=False):
        self.internal = internal
        self.nonce = uuid4().hex
        self.password = secrets.token_urlsafe(32)
        # Старые тесты ожидают это имя; владельца подтверждают ID и учетные данные.
        self.database = "crypt_monitoring"
        self.network_id = None
        self.containers = {}
        self.ports = {}

    def inspect_container(self, container_id):
        """Read Docker metadata; callers must verify ownership before using it."""
        return json.loads(docker("inspect", container_id))[0]

    def verify_owner(self, resource):
        """Require the label assigned by this runner for a resource or Config."""
        if (resource.get("Labels") or {}).get(LABEL) != self.nonce:
            raise IsolationError("Принадлежность ресурса runner не подтверждена.")

    def verify(self):
        network = json.loads(docker("network", "inspect", self.network_id))[0]
        self.verify_owner(network)
        if (
            network["Driver"] != "bridge"
            or network["Id"] != self.network_id
            or bool(network.get("Internal")) != self.internal
        ):
            raise IsolationError("Тип собственной сети Docker не подтвержден.")
        for service, container_id in self.containers.items():
            data = self.inspect_container(container_id)
            self.verify_owner(data["Config"])
            if data["Id"] != container_id or not data["State"]["Running"]:
                raise IsolationError("Временный контейнер не подтвержден.")
            networks = data["NetworkSettings"]["Networks"].values()
            if [item["NetworkID"] for item in networks] != [self.network_id]:
                raise IsolationError("Контейнер подключен к посторонней сети.")
            if data["HostConfig"]["Privileged"] or any(
                mount["Type"] != "tmpfs" for mount in data["Mounts"]
            ):
                raise IsolationError("Постоянные тома и привилегии запрещены.")
            port = "5432/tcp" if service == "postgres" else "6379/tcp"
            if self.internal:
                if data["HostConfig"].get("PortBindings") or data["NetworkSettings"][
                    "Ports"
                ].get(port):
                    raise IsolationError("Публикация портов внутренней сети запрещена.")
                continue
            bindings = data["HostConfig"]["PortBindings"].get(port)
            actual = data["NetworkSettings"]["Ports"].get(port)
            if not bindings or len(actual or []) != 1:
                raise IsolationError("Публикация порта не подтверждена.")
            endpoint = actual[0]
            if endpoint["HostIp"] != "127.0.0.1":
                raise IsolationError("Порт должен быть доступен только локально.")
            if int(endpoint["HostPort"]) != self.ports[service]:
                raise IsolationError("Порт временного контейнера изменился.")

    def _start(self, service, image, port, *arguments):
        container_id = docker(
            "run",
            "-d",
            "--pull=never",
            "--network",
            self.network_id,
            "--label",
            f"{LABEL}={self.nonce}",
            *([] if self.internal else ["-p", f"127.0.0.1::{port}"]),
            *arguments,
            image,
            *(
                [
                    "sh",
                    "-c",
                    'exec redis-server --save "" --appendonly no '
                    '--requirepass "$CRYPT9_REDIS_PASSWORD"',
                ]
                if service == "redis"
                else []
            ),
        )
        self.containers[service] = container_id
        if not self.internal:
            data = self.inspect_container(container_id)
            self.ports[service] = int(
                data["NetworkSettings"]["Ports"][f"{port}/tcp"][0]["HostPort"]
            )

    def start(self):
        context = json.loads(docker("context", "inspect"))[0]
        for endpoint in (
            context["Endpoints"]["docker"]["Host"],
            os.environ.get("DOCKER_HOST"),
        ):
            if endpoint and not endpoint.startswith(("npipe:////./pipe/", "unix:///")):
                raise IsolationError("Требуется локальный Docker daemon.")
        self.network_id = docker(
            "network",
            "create",
            "--driver",
            "bridge",
            *(["--internal"] if self.internal else []),
            "--label",
            f"{LABEL}={self.nonce}",
            "crypt9-" + self.nonce,
        )
        with patch.dict(
            os.environ,
            {
                "POSTGRES_PASSWORD": self.password,
                "POSTGRES_DB": self.database,
                "CRYPT9_REDIS_PASSWORD": self.password,
            },
        ):
            self._start(
                "postgres",
                "postgres:18-alpine",
                5432,
                "--tmpfs",
                "/var/lib/postgresql",
                "--env",
                "POSTGRES_PASSWORD",
                "--env",
                "POSTGRES_DB",
            )
            self._start(
                "redis",
                "redis:7-alpine",
                6379,
                "--tmpfs",
                "/data",
                "--env",
                "CRYPT9_REDIS_PASSWORD",
            )
        self.verify()
        for service, container_id in self.containers.items():
            command = (
                ["pg_isready", "-h", "127.0.0.1", "-U", "postgres", "-d", self.database]
                if service == "postgres"
                else [
                    "sh",
                    "-c",
                    'REDISCLI_AUTH="$CRYPT9_REDIS_PASSWORD" redis-cli ping',
                ]
            )
            for _ in range(60):
                result = subprocess.run(
                    ["docker", "exec", container_id, *command],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if result.returncode == 0:
                    break
                time.sleep(0.5)
            else:
                raise IsolationError("Временный сервис не запустился.")

    def redis_url(self, database):
        return f"redis://:{self.password}@127.0.0.1:{self.ports['redis']}/{database}"

    def validate_redis_url(self, url, database=0):
        if url != self.redis_url(database):
            raise IsolationError("Redis не принадлежит текущему запуску тестов.")

    def validate_database(self, parameters):
        if parameters.keys() - {
            "host",
            "port",
            "user",
            "password",
            "dbname",
            "client_encoding",
            "connect_timeout",
            "application_name",
        }:
            raise IsolationError("Дополнительные параметры PostgreSQL запрещены.")
        if any(
            name in os.environ
            for name in (
                "PGHOSTADDR",
                "PGSERVICE",
                "PGSERVICEFILE",
                "PGSYSCONFDIR",
                "PGPASSFILE",
                "PGOPTIONS",
            )
        ):
            raise IsolationError("Непроверенные настройки libpq запрещены.")
        expected = {
            "host": "127.0.0.1",
            "port": str(self.ports["postgres"]),
            "user": "postgres",
            "password": self.password,
        }
        if any(str(parameters.get(key)) != value for key, value in expected.items()):
            raise IsolationError("PostgreSQL не принадлежит текущему запуску тестов.")
        if parameters.get("dbname") not in {
            "postgres",
            self.database,
            "test_" + self.database,
        }:
            raise IsolationError("Параметры PostgreSQL не разрешены runner.")

    def validate_settings(self):
        from django.conf import settings

        db = settings.DATABASES["default"]
        self.validate_database(
            {
                "host": db["HOST"],
                "port": db["PORT"],
                "user": db["USER"],
                "password": db["PASSWORD"],
                "dbname": db["NAME"],
            }
        )
        for name, number in (
            ("CELERY_BROKER_URL", 0),
            ("CELERY_RESULT_BACKEND", 1),
            ("CELERY_SNAPSHOT_LOCK_URL", 2),
        ):
            self.validate_redis_url(getattr(settings, name), number)
        self.validate_redis_url(os.environ.get("CRYPT9_TEST_REDIS_URL"))
        for alias, number in (("default", 3), ("analytics", 4)):
            cache = settings.CACHES.get(alias, {})
            if cache.get("BACKEND") != "django_redis.cache.RedisCache":
                raise IsolationError(
                    "Для тестов требуется временный django-redis cache."
                )
            self.validate_redis_url(cache.get("LOCATION"), number)

    def environment(self):
        return {
            "DJANGO_SETTINGS_MODULE": "config.settings",
            "DJANGO_SECRET_KEY": secrets.token_urlsafe(32),
            "DJANGO_DEBUG": "False",
            "DJANGO_ALLOWED_HOSTS": "localhost,127.0.0.1",
            "DJANGO_NUM_PROXIES": "0",
            "EXCHANGE_PROVIDER": "coingecko",
            "POSTGRES_DB": self.database,
            "POSTGRES_USER": "postgres",
            "POSTGRES_PASSWORD": self.password,
            "POSTGRES_HOST": "127.0.0.1",
            "POSTGRES_PORT": str(self.ports["postgres"]),
            "CRYPT9_TEST_REDIS_URL": self.redis_url(0),
            "CELERY_BROKER_URL": self.redis_url(0),
            "CELERY_RESULT_BACKEND": self.redis_url(1),
            "CELERY_SNAPSHOT_LOCK_URL": self.redis_url(2),
            "DJANGO_THROTTLE_CACHE_URL": self.redis_url(3),
            "DJANGO_ANALYTICS_CACHE_URL": self.redis_url(4),
        }

    def close(self):
        errors = []
        for container_id in reversed(list(self.containers.values())):
            try:
                data = self.inspect_container(container_id)
                self.verify_owner(data["Config"])
                if data["Id"] != container_id:
                    raise IsolationError("Удаление чужого контейнера запрещено.")
                docker("rm", "-f", "-v", container_id)
            except IsolationError as exc:
                errors.append(exc)
        if self.network_id:
            try:
                network = json.loads(docker("network", "inspect", self.network_id))[0]
                self.verify_owner(network)
                docker("network", "rm", self.network_id)
            except IsolationError as exc:
                errors.append(exc)
        if errors:
            raise IsolationError("Очистка временных ресурсов не завершена.")


@contextmanager
def isolated_services():
    global _active_environment

    if _active_environment is not None:
        raise IsolationError("Повторное создание тестовой среды запрещено.")
    environment = TemporaryServices()
    try:
        environment.start()
        _active_environment = environment
        with patch.dict(os.environ, environment.environment()):
            # До первого импорта клиента исключаем запись в рабочие каталоги.
            os.environ.pop("PROMETHEUS_MULTIPROC_DIR", None)
            os.environ.pop("prometheus_multiproc_dir", None)
            os.environ["LOGSTASH_ENABLED"] = "false"
            os.environ["DJANGO_ENVIRONMENT"] = "development"
            os.environ["SENTRY_DSN"] = ""
            yield environment
    finally:
        _active_environment = None
        environment.close()


@contextmanager
def guard_connections():
    original_connect = psycopg2.connect
    original_socket_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_getaddrinfo = socket.getaddrinfo

    def connect(dsn=None, connection_factory=None, cursor_factory=None, **kwargs):
        environment = require_environment()
        if connection_factory is not None or any(
            key in kwargs for key in ("async", "async_")
        ):
            raise IsolationError("Особые режимы подключения PostgreSQL запрещены.")
        try:
            parameters = parse_dsn(make_dsn(dsn, **kwargs))
            normalized_dsn = make_dsn(**parameters)
        except (psycopg2.ProgrammingError, TypeError, ValueError):
            raise IsolationError(
                "Не удалось безопасно разобрать параметры БД."
            ) from None
        environment.validate_database(parameters)
        return original_connect(normalized_dsn, cursor_factory=cursor_factory)

    def check_address(address):
        environment = require_environment()
        if address not in {
            ("127.0.0.1", environment.ports["postgres"]),
            ("127.0.0.1", environment.ports["redis"]),
        }:
            raise IsolationError("Сетевой адрес не принадлежит временной среде.")

    def socket_connect(client, address):
        check_address(address)
        return original_socket_connect(client, address)

    def connect_ex(client, address):
        check_address(address)
        return original_connect_ex(client, address)

    def getaddrinfo(host, port, *args, **kwargs):
        check_address((host, int(port)))
        return original_getaddrinfo(host, port, *args, **kwargs)

    with (
        patch("psycopg2.connect", connect),
        patch("socket.socket.connect", socket_connect),
        patch("socket.socket.connect_ex", connect_ex),
        patch("socket.getaddrinfo", getaddrinfo),
    ):
        yield
