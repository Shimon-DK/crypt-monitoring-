"""Проверяет запрет подключений без подтверждения владельца сервисов."""

import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import Literal, TypedDict
from unittest.mock import Mock
from urllib.parse import urlencode

import psycopg2
import pytest
from psycopg2.extensions import make_dsn, parse_dsn

from test_support import isolation
from test_support.isolation import IsolationError, TemporaryServices, guard_connections


class ConnectionOverrides(TypedDict, total=False):
    host: str
    port: str
    user: str
    password: str
    dbname: str


@pytest.fixture
def environment():
    instance = TemporaryServices()
    instance.ports = {"postgres": 15432, "redis": 16379}
    return instance


def test_cache_url_is_owned_and_separate_from_celery(environment):
    values = environment.environment()
    assert bool(values["DJANGO_THROTTLE_CACHE_URL"] == environment.redis_url(3))
    assert bool(values["DJANGO_ANALYTICS_CACHE_URL"] == environment.redis_url(4))


def test_public_inspection_and_owner_verification(environment, monkeypatch):
    data = {
        "Id": "owned-id",
        "Config": {"Labels": {isolation.LABEL: environment.nonce}},
    }
    inspect = Mock(return_value=json.dumps([data]))
    monkeypatch.setattr(isolation, "docker", inspect)
    actual = environment.inspect_container("owned-id")
    assert actual == data
    inspect.assert_called_once_with("inspect", "owned-id")
    environment.verify_owner(actual["Config"])
    with pytest.raises(IsolationError):
        environment.verify_owner({"Labels": {isolation.LABEL: "foreign"}})


@pytest.mark.parametrize("alias, number", [("default", 3), ("analytics", 4)])
@pytest.mark.parametrize("fault", ["backend", "location", "missing"])
def test_foreign_cache_is_rejected(
    environment, settings, monkeypatch, fault, alias, number
):
    values = environment.environment()
    settings.DATABASES = {
        "default": {
            "HOST": values["POSTGRES_HOST"],
            "PORT": values["POSTGRES_PORT"],
            "USER": values["POSTGRES_USER"],
            "PASSWORD": values["POSTGRES_PASSWORD"],
            "NAME": values["POSTGRES_DB"],
        }
    }
    for name in (
        "CELERY_BROKER_URL",
        "CELERY_RESULT_BACKEND",
        "CELERY_SNAPSHOT_LOCK_URL",
    ):
        setattr(settings, name, values[name])
    monkeypatch.setenv("CRYPT9_TEST_REDIS_URL", values["CRYPT9_TEST_REDIS_URL"])
    settings.CACHES = {
        name: {**settings.CACHES[name], "LOCATION": environment.redis_url(db)}
        for name, db in (("default", 3), ("analytics", 4))
    }
    environment.validate_settings()
    configuration = settings.CACHES[alias].copy()
    if fault == "backend":
        configuration["BACKEND"] = "django.core.cache.backends.locmem.LocMemCache"
    else:
        configuration["LOCATION"] = f"redis://127.0.0.1:6379/{number}"
    settings.CACHES = {**settings.CACHES, alias: configuration}
    if fault == "missing":
        settings.CACHES.pop(alias)

    with pytest.raises(IsolationError):
        environment.validate_settings()


@pytest.mark.parametrize(
    "configuration",
    [
        {},
        {"CRYPT9_TEST_REDIS_URL": "redis://127.0.0.1:6379/0"},
        {"CRYPT9_TEST_REDIS_URL": "redis://127.0.0.1:16379/0"},
        {"CRYPT9_ISOLATED_DOCKER": "1", "POSTGRES_DB": "test_example"},
    ],
)
def test_environment_variables_do_not_grant_access(monkeypatch, configuration):
    monkeypatch.setattr(isolation, "_active_environment", None)
    for name, value in configuration.items():
        monkeypatch.setenv(name, value)
    database_connect = Mock()
    network_connect = Mock()
    resolve = Mock()
    monkeypatch.setattr(psycopg2, "connect", database_connect)
    monkeypatch.setattr(socket.socket, "connect", network_connect)
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    with guard_connections(), socket.socket() as client:
        with pytest.raises(IsolationError):
            psycopg2.connect(host="127.0.0.1", port=5432, dbname="test_example")
        with pytest.raises(IsolationError):
            client.connect(("127.0.0.1", 6379))
        with pytest.raises(IsolationError):
            client.connect_ex(("127.0.0.1", 6379))
        with pytest.raises(IsolationError):
            socket.getaddrinfo("example.com", 443)
    database_connect.assert_not_called()
    network_connect.assert_not_called()
    resolve.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "redis://127.0.0.1:6379/0",
        "redis://127.0.0.1:16379/0",
        "redis://127.0.0.1/0",
        "http://127.0.0.1:16379/0",
        "redis://example.com:16379/0",
        "redis://127.0.0.1:16379/0?port=6379",
    ],
)
def test_arbitrary_redis_url_is_rejected(environment, url):
    with pytest.raises(IsolationError):
        environment.validate_redis_url(url)


@pytest.mark.parametrize(
    "change",
    [
        {"host": "example.com"},
        {"port": "5432"},
        {"password": "wrong"},
        {"dbname": "test_other"},
        {"hostaddr": "127.0.0.1"},
        {"service": "test"},
    ],
)
def test_database_parameters_are_checked_before_driver(
    environment, monkeypatch, change
):
    monkeypatch.setattr(isolation, "_active_environment", environment)
    connect = Mock()
    monkeypatch.setattr(psycopg2, "connect", connect)
    parameters = {
        "host": "127.0.0.1",
        "port": "15432",
        "user": "postgres",
        "password": environment.password,
        "dbname": environment.database,
        **change,
    }
    with guard_connections(), pytest.raises(IsolationError):
        psycopg2.connect(**parameters)
    connect.assert_not_called()


def test_confirmed_connections_reach_driver(environment, monkeypatch):
    monkeypatch.setattr(isolation, "_active_environment", environment)
    database_connect = Mock()
    network_connect = Mock()
    monkeypatch.setattr(psycopg2, "connect", database_connect)
    monkeypatch.setattr(socket.socket, "connect", network_connect)
    with guard_connections(), socket.socket() as client:
        psycopg2.connect(
            host="127.0.0.1",
            port=15432,
            user="postgres",
            password=environment.password,
            dbname=environment.database,
        )
        client.connect(("127.0.0.1", 16379))
        with pytest.raises(IsolationError):
            client.connect(("127.0.0.1", 6379))
    database_connect.assert_called_once()
    network_connect.assert_called_once()
    environment.validate_redis_url(environment.redis_url(0))


@pytest.fixture
def database_parameters(environment):
    return {
        "host": "127.0.0.1",
        "port": "15432",
        "user": "postgres",
        "password": environment.password,
        "dbname": environment.database,
    }


@pytest.fixture
def database_driver(environment, monkeypatch):
    driver = Mock()
    monkeypatch.setattr(isolation, "_active_environment", environment)
    monkeypatch.setattr(psycopg2, "connect", driver)
    with guard_connections():
        yield driver


@pytest.mark.parametrize("named", [False, True])
def test_safe_dsn_reaches_driver(database_driver, database_parameters, named):
    dsn = make_dsn(**database_parameters)
    if named:
        psycopg2.connect(dsn=dsn)
    else:
        psycopg2.connect(dsn)
    assert database_driver.call_count == 1
    actual = parse_dsn(database_driver.call_args.args[0])
    assert bool(actual == database_parameters)


@pytest.mark.parametrize(
    "change",
    [
        {"hostaddr": "203.0.113.55"},
        {"hostaddr": "127.0.0.1"},
        {"host": "example.com"},
        {"host": "127.0.0.1,example.com"},
        {"port": "5432"},
        {"user": "other"},
        {"password": "other"},
        {"dbname": "other"},
        {"service": "other"},
        {"passfile": "other"},
        {"options": "-c search_path=other"},
        {"sslkey": "other"},
    ],
)
@pytest.mark.parametrize("named", [False, True])
def test_unsafe_dsn_never_reaches_driver(
    database_driver, database_parameters, change, named
):
    dsn = make_dsn(**{**database_parameters, **change})
    with pytest.raises(IsolationError):
        if named:
            psycopg2.connect(dsn=dsn)
        else:
            psycopg2.connect(dsn)
    assert database_driver.call_count == 0


@pytest.mark.parametrize("field", ["host", "port", "user", "password", "dbname"])
@pytest.mark.parametrize("override_is_safe", [False, True])
def test_explicit_parameters_override_dsn(
    database_driver,
    database_parameters,
    field: Literal["host", "port", "user", "password", "dbname"],
    override_is_safe,
):
    initial = dict(database_parameters)
    initial[field] = "other" if override_is_safe else database_parameters[field]
    override: ConnectionOverrides = {}
    override[field] = database_parameters[field] if override_is_safe else "other"
    dsn = make_dsn(**initial)
    if override_is_safe:
        psycopg2.connect(dsn=dsn, **override)
        assert database_driver.call_count == 1
        actual = parse_dsn(database_driver.call_args.args[0])
        assert bool(actual == database_parameters)
    else:
        with pytest.raises(IsolationError):
            psycopg2.connect(dsn=dsn, **override)
        assert database_driver.call_count == 0


@pytest.mark.parametrize("extra", [{}, {"hostaddr": None}])
def test_keyword_dsn_cannot_hide_hostaddr(database_driver, database_parameters, extra):
    with pytest.raises(IsolationError):
        psycopg2.connect(dsn="hostaddr=203.0.113.55", **database_parameters, **extra)
    assert database_driver.call_count == 0


@pytest.mark.parametrize("unsafe", [False, True])
def test_uri_dsn_is_checked_before_driver(database_driver, database_parameters, unsafe):
    parameters = dict(database_parameters)
    if unsafe:
        parameters["hostaddr"] = "203.0.113.55"
    dsn = "postgresql:///?" + urlencode(parameters)
    if unsafe:
        with pytest.raises(IsolationError):
            psycopg2.connect(dsn=dsn)
        assert database_driver.call_count == 0
    else:
        psycopg2.connect(dsn=dsn)
        assert database_driver.call_count == 1
        actual = parse_dsn(database_driver.call_args.args[0])
        assert bool(actual == database_parameters)


@pytest.mark.parametrize("last_host", ["127.0.0.1", "example.com"])
def test_repeated_dsn_keys_use_final_value(
    database_driver, database_parameters, last_host
):
    dsn = make_dsn(**database_parameters) + " host=" + last_host
    if last_host == "127.0.0.1":
        psycopg2.connect(dsn=dsn)
        assert database_driver.call_count == 1
        assert database_driver.call_args.args[0].count("host=") == 1
    else:
        with pytest.raises(IsolationError):
            psycopg2.connect(dsn=dsn)
        assert database_driver.call_count == 0


@pytest.mark.parametrize(
    "extra",
    [
        {"database": "other"},
        {"host": None},
        {"unknown_option": "other"},
    ],
)
def test_conflicting_or_invalid_parameters_are_rejected(
    database_driver, database_parameters, extra
):
    parameters = {**database_parameters, **extra}
    with pytest.raises(IsolationError):
        psycopg2.connect(**parameters)
    assert database_driver.call_count == 0


def test_duplicate_dsn_argument_is_rejected(database_driver, database_parameters):
    dsn = make_dsn(**database_parameters)
    with pytest.raises(TypeError):
        # Намеренно дублируем аргумент для проверки защиты до вызова драйвера.
        psycopg2.connect(dsn, dsn=dsn)  # type: ignore[call-overload]
    assert database_driver.call_count == 0


@pytest.mark.parametrize("dsn", ["host='unterminated", object()])
def test_unparseable_dsn_is_rejected(database_driver, dsn):
    with pytest.raises(IsolationError, match="безопасно разобрать"):
        psycopg2.connect(dsn=dsn)
    assert database_driver.call_count == 0


@pytest.mark.parametrize(
    "extra",
    [
        {"connection_factory": Mock()},
        {"async": True},
        {"async_": True},
    ],
)
def test_special_connection_modes_are_rejected(
    database_driver, database_parameters, extra
):
    with pytest.raises(IsolationError):
        psycopg2.connect(**database_parameters, **extra)
    assert database_driver.call_count == 0


@pytest.mark.parametrize(
    "name",
    [
        "PGHOSTADDR",
        "PGSERVICE",
        "PGSERVICEFILE",
        "PGSYSCONFDIR",
        "PGPASSFILE",
        "PGOPTIONS",
    ],
)
def test_unsafe_libpq_environment_is_rejected(
    database_driver, database_parameters, monkeypatch, name
):
    monkeypatch.setenv(name, "other")
    with pytest.raises(IsolationError):
        psycopg2.connect(**database_parameters)
    assert database_driver.call_count == 0


def test_explicit_parameters_dominate_basic_libpq_environment(
    database_driver, database_parameters, monkeypatch
):
    for name in ("PGHOST", "PGPORT", "PGUSER", "PGPASSWORD", "PGDATABASE"):
        monkeypatch.setenv(name, "other")
    psycopg2.connect(**database_parameters)
    assert database_driver.call_count == 1
    actual = parse_dsn(database_driver.call_args.args[0])
    assert bool(actual == database_parameters)


@pytest.mark.parametrize("fault", ["owner", "network", "external", "mount", "port"])
def test_docker_inspection_rejects_foreign_resources(environment, monkeypatch, fault):
    environment.network_id = "network-id"
    environment.containers = {"redis": "container-id"}
    network = {
        "Id": "network-id",
        "Driver": "bridge",
        "Internal": False,
        "Labels": {isolation.LABEL: environment.nonce},
    }
    labels = {isolation.LABEL: environment.nonce}
    mounts: list[dict[str, str]] = []
    endpoint = {"HostIp": "127.0.0.1", "HostPort": "16379"}
    container = {
        "Id": "container-id",
        "State": {"Running": True},
        "Mounts": mounts,
        "Config": {"Labels": labels},
        "HostConfig": {"Privileged": False, "PortBindings": {"6379/tcp": [{}]}},
        "NetworkSettings": {
            "Networks": {"test": {"NetworkID": "network-id"}},
            "Ports": {"6379/tcp": [endpoint]},
        },
    }
    if fault == "owner":
        labels[isolation.LABEL] = "foreign"
    elif fault == "network":
        network["Id"] = "foreign-network"
    elif fault == "external":
        network["Internal"] = True
    elif fault == "mount":
        mounts.append({"Type": "bind"})
    else:
        endpoint["HostPort"] = "6379"
    monkeypatch.setattr(
        isolation,
        "docker",
        lambda *args: json.dumps([network if args[0] == "network" else container]),
    )
    with pytest.raises(IsolationError):
        environment.verify()


def test_cleanup_does_not_remove_foreign_container(environment, monkeypatch):
    environment.containers = {"redis": "foreign-id"}
    docker = Mock(
        return_value=json.dumps(
            [
                {
                    "Id": "foreign-id",
                    "Config": {"Labels": {isolation.LABEL: "foreign"}},
                }
            ]
        )
    )
    monkeypatch.setattr(isolation, "docker", docker)
    with pytest.raises(IsolationError):
        environment.close()
    assert [call.args[0] for call in docker.call_args_list] == ["inspect"]


def test_partial_start_failure_still_cleans_resources(monkeypatch):
    environment = Mock()
    environment.start.side_effect = IsolationError("Тестовый отказ запуска")
    monkeypatch.setattr(isolation, "TemporaryServices", lambda: environment)
    monkeypatch.setattr(isolation, "_active_environment", None)
    with pytest.raises(IsolationError):
        with isolation.isolated_services():
            pytest.fail("Запуск должен завершиться до тестов")
    environment.close.assert_called_once()
    assert isolation._active_environment is None


@pytest.mark.parametrize(
    "endpoint",
    [
        "tcp://127.0.0.1:2375",
        "tcp://example.com:2376",
        "ssh://example.com",
    ],
)
def test_remote_daemon_is_rejected_before_resource_creation(
    environment, monkeypatch, endpoint
):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    docker = Mock(
        return_value=json.dumps(
            [
                {
                    "Endpoints": {"docker": {"Host": endpoint}},
                }
            ]
        )
    )
    monkeypatch.setattr(isolation, "docker", docker)
    with pytest.raises(IsolationError):
        environment.start()
    docker.assert_called_once_with("context", "inspect")


def test_remote_docker_host_override_is_rejected(environment, monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "tcp://example.com:2376")
    docker = Mock(
        return_value=json.dumps(
            [
                {
                    "Endpoints": {"docker": {"Host": "npipe:////./pipe/test"}},
                }
            ]
        )
    )
    monkeypatch.setattr(isolation, "docker", docker)
    with pytest.raises(IsolationError):
        environment.start()
    docker.assert_called_once_with("context", "inspect")


@pytest.mark.parametrize(
    "scenario",
    [
        "ordinary",
        "wrong_address",
        "working_redis",
        "incomplete",
    ],
)
def test_plain_pytest_never_reaches_database_setup(scenario):
    environment = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP"}
    }
    environment.update(
        {
            "DJANGO_SECRET_KEY": "isolation-subprocess-check",
            "DJANGO_DEBUG": "False",
            "EXCHANGE_PROVIDER": "coingecko",
            "POSTGRES_DB": "test_unconfirmed",
            "POSTGRES_USER": "unused",
            "POSTGRES_PASSWORD": "unused",
            "POSTGRES_HOST": "127.0.0.1",
            "POSTGRES_PORT": "5432",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    if scenario == "wrong_address":
        environment["POSTGRES_HOST"] = "example.com"
    elif scenario == "working_redis":
        environment["CRYPT9_TEST_REDIS_URL"] = "redis://127.0.0.1:6379/0"
    elif scenario == "incomplete":
        environment.pop("POSTGRES_HOST")
    script = """
import json
from unittest.mock import patch
import pytest
import django
import psycopg2
from django.core.exceptions import ImproperlyConfigured

original_setup = django.setup
startup = {'blocked': False}

def checked_setup(*args, **kwargs):
    from test_support.isolation import IsolationError
    try:
        psycopg2.connect(host='127.0.0.1', port=5432, dbname='test_unconfirmed')
    except IsolationError:
        startup['blocked'] = True
    else:
        raise AssertionError('Подключение до загрузки Django не заблокировано')
    return original_setup(*args, **kwargs)

with (
    patch('dotenv.load_dotenv', return_value=False),
    patch('django.setup', checked_setup),
    patch('psycopg2.connect') as connect,
    patch('django.test.utils.setup_databases') as setup,
):
    try:
        code = int(pytest.main([
            'tests/test_snapshot_lock_worker.py', '-q', '-p', 'no:cacheprovider',
        ]))
    except (ImproperlyConfigured, ImportError):
        code = 1
    print(json.dumps({'code': code, 'connect': connect.call_count,
                      'setup': setup.call_count, 'startup': startup['blocked']}))
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, "Проверка запрета подключений не завершилась"
    data = json.loads(result.stdout.strip().splitlines()[-1])
    assert data == {
        "code": 1 if scenario == "incomplete" else 0,
        "connect": 0,
        "setup": 0,
        "startup": scenario != "incomplete",
    }
