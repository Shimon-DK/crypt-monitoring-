"""Проверки инфраструктуры без рабочего .env, БД и Docker Engine."""

import configparser
import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
from django.core.exceptions import DisallowedHost, ImproperlyConfigured
from django.core.management.base import CommandError
from django.http import HttpRequest
from django.test import override_settings

from crypto.management.commands import check_runtime_health as health

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def infrastructure_environment(monkeypatch):
    values = {
        "DJANGO_SETTINGS_MODULE": "config.typing_settings",
        "DJANGO_SECRET_KEY": "synthetic-django-test-only",
        "DJANGO_DEBUG": "False",
        "EXCHANGE_PROVIDER": "coingecko",
        "POSTGRES_DB": "unused",
        "POSTGRES_USER": "unused",
        "POSTGRES_PASSWORD": "synthetic-postgres-test-only",
        "POSTGRES_HOST": "127.0.0.1",
        "POSTGRES_PORT": "1",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    for name in ("DJANGO_ALLOWED_HOSTS", "DJANGO_NUM_PROXIES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args, **kwargs: False)


def configured_settings():
    return runpy.run_path(str(ROOT / "config/settings.py"))


def test_original_host_and_proxy_defaults(infrastructure_environment):
    configured = configured_settings()
    assert configured["ALLOWED_HOSTS"] == ["localhost", "127.0.0.1"]
    assert configured["REST_FRAMEWORK"]["NUM_PROXIES"] == 0


def test_explicit_hosts_and_proxy_count(infrastructure_environment, monkeypatch):
    monkeypatch.setenv(
        "DJANGO_ALLOWED_HOSTS", " localhost, API.example.com, .example.org, [::1] "
    )
    monkeypatch.setenv("DJANGO_NUM_PROXIES", " 1 ")
    configured = configured_settings()
    assert configured["ALLOWED_HOSTS"] == [
        "localhost",
        "api.example.com",
        ".example.org",
        "[::1]",
    ]
    assert configured["REST_FRAMEWORK"]["NUM_PROXIES"] == 1


@pytest.mark.parametrize(
    "value, expected, request_host",
    [
        ("example.com", "example.com", "example.com"),
        ("example.com.", "example.com", "example.com."),
        (".example.com", ".example.com", "example.com"),
        (".example.com", ".example.com", "api.example.com"),
        (".example.com.", ".example.com", "example.com."),
        (".example.com.", ".example.com", "api.example.com."),
        ("localhost.", "localhost", "localhost.:8000"),
        ("[::1]", "[::1]", "[::1]:8000"),
    ],
)
def test_hosts_normalize_and_match_django(
    infrastructure_environment, monkeypatch, value, expected, request_host
):
    monkeypatch.setenv("DJANGO_ALLOWED_HOSTS", value)
    hosts = configured_settings()["ALLOWED_HOSTS"]
    request = HttpRequest()
    request.META["HTTP_HOST"] = request_host
    with override_settings(
        ALLOWED_HOSTS=hosts, DEBUG=False, USE_X_FORWARDED_HOST=False
    ):
        assert request.get_host() == request_host
    assert hosts == [expected]


@pytest.mark.parametrize(
    "value, request_host",
    [
        ("example.com.", "other.example.com"),
        (".example.com.", "notexample.com"),
        (".example.com.", "example.com.evil.test"),
        ("localhost.", "evil.test"),
        ("[::1]", "[::2]"),
    ],
)
def test_hosts_reject_unlisted_django_request(
    infrastructure_environment, monkeypatch, value, request_host
):
    monkeypatch.setenv("DJANGO_ALLOWED_HOSTS", value)
    hosts = configured_settings()["ALLOWED_HOSTS"]
    request = HttpRequest()
    request.META["HTTP_HOST"] = request_host
    with (
        override_settings(ALLOWED_HOSTS=hosts, DEBUG=False, USE_X_FORWARDED_HOST=False),
        pytest.raises(DisallowedHost),
    ):
        request.get_host()


@pytest.mark.parametrize(
    "value",
    [
        "",
        " ",
        "localhost,",
        "*",
        "http://localhost",
        "localhost:80",
        "a/b",
        "a..b",
        "-bad.local",
        "a_b.local",
        "[invalid]",
        "[fe80::1%eth0]",
        "a" * 64 + ".local",
        "example.com..",
        ".example.com..",
        ".",
        "..",
        "[::1].",
    ],
)
def test_invalid_hosts_fail_without_echoing_input(
    infrastructure_environment, monkeypatch, value
):
    monkeypatch.setenv("DJANGO_ALLOWED_HOSTS", value)
    with pytest.raises(ImproperlyConfigured, match="DJANGO_ALLOWED_HOSTS"):
        configured_settings()


@pytest.mark.parametrize(
    "value", ["", " ", "-1", "+1", "1.5", "true", "one", "١", "1_0", "1\n2"]
)
def test_invalid_proxy_counts_fail(infrastructure_environment, monkeypatch, value):
    monkeypatch.setenv("DJANGO_NUM_PROXIES", value)
    with pytest.raises(ImproperlyConfigured) as error:
        configured_settings()
    assert str(error.value) == (
        "DJANGO_NUM_PROXIES должен быть целым неотрицательным числом."
    )


@pytest.mark.parametrize("value, expected", [("0", 0), (" 12 ", 12), ("00012", 12)])
def test_proxy_count_preserves_integer_values(
    infrastructure_environment, monkeypatch, value, expected
):
    monkeypatch.setenv("DJANGO_NUM_PROXIES", value)
    actual = configured_settings()["REST_FRAMEWORK"]["NUM_PROXIES"]
    assert type(actual) is int and actual == expected


@pytest.fixture
def set_integer_digit_limit():
    previous = sys.get_int_max_str_digits()
    try:
        yield sys.set_int_max_str_digits
    finally:
        sys.set_int_max_str_digits(previous)


def test_proxy_count_accepts_active_digit_limit(
    infrastructure_environment, monkeypatch, set_integer_digit_limit
):
    set_integer_digit_limit(640)
    value = "1" * 640
    monkeypatch.setenv("DJANGO_NUM_PROXIES", value)
    assert configured_settings()["NUM_PROXIES"] == int(value)


@pytest.mark.parametrize("digit", ["0", "1"])
def test_proxy_count_rejects_exceeded_digit_limit(
    infrastructure_environment, monkeypatch, set_integer_digit_limit, digit
):
    set_integer_digit_limit(640)
    monkeypatch.setenv("DJANGO_NUM_PROXIES", digit * 641)
    with pytest.raises(ImproperlyConfigured) as error:
        configured_settings()
    assert str(error.value) == (
        "DJANGO_NUM_PROXIES должен быть целым неотрицательным числом."
    )


def test_proxy_count_respects_disabled_digit_limit(
    infrastructure_environment, monkeypatch, set_integer_digit_limit
):
    set_integer_digit_limit(0)
    value = "1" * 5000
    monkeypatch.setenv("DJANGO_NUM_PROXIES", value)
    actual = configured_settings()["NUM_PROXIES"]
    assert type(actual) is int and actual == int(value)


@pytest.fixture
def dependency_clients(infrastructure_environment, monkeypatch):
    database = MagicMock()
    database.cursor.return_value.__enter__.return_value.fetchone.return_value = (1,)
    connect = Mock(return_value=database)
    redis = Mock()
    redis.ping.return_value = True
    monkeypatch.setattr("crypto.health.psycopg2.connect", connect)
    monkeypatch.setattr(health.Redis, "from_url", Mock(return_value=redis))
    return database, redis, connect


def test_health_closes_all_dependency_clients(dependency_clients):
    database, redis, connect = dependency_clients
    health.check_dependencies()
    database.close.assert_called_once()
    assert redis.close.call_count == 4
    assert connect.call_args.kwargs["connect_timeout"] == 2


def test_database_query_failure_closes_connection(dependency_clients):
    database, redis, _ = dependency_clients
    cursor = database.cursor.return_value.__enter__.return_value
    cursor.execute.side_effect = RuntimeError("synthetic-private-detail")
    with pytest.raises(CommandError, match="Сервис или его зависимости не готовы"):
        health.Command().handle(service="web")
    database.close.assert_called_once()
    redis.ping.assert_not_called()


@pytest.mark.parametrize("service", ["web", "worker", "beat"])
def test_dependency_outage_never_reports_healthy(dependency_clients, service):
    database, redis, _ = dependency_clients
    redis.ping.side_effect = RuntimeError("synthetic-private-detail")
    with pytest.raises(CommandError) as error:
        health.Command().handle(service=service)
    assert "synthetic-private-detail" not in str(error.value)
    database.close.assert_called_once()
    redis.close.assert_called_once()


@pytest.mark.parametrize("status", [200, 302, 500])
def test_web_health_requires_http_200_and_closes_http(
    dependency_clients, monkeypatch, status
):
    http = Mock()
    http.getresponse.return_value.status = status
    monkeypatch.setattr(health, "HTTPConnection", Mock(return_value=http))
    if status == 200:
        health.Command().handle(service="web")
    else:
        with pytest.raises(CommandError):
            health.Command().handle(service="web")
    http.close.assert_called_once()


@pytest.mark.parametrize("reply", [True, False, None])
def test_worker_health_requires_its_own_pong(dependency_clients, monkeypatch, reply):
    monkeypatch.setattr(health.socket, "gethostname", lambda: "test-worker")
    result = (
        None
        if reply is None
        else [{"worker@test-worker" if reply else "other-worker": {"ok": "pong"}}]
    )
    ping = Mock(return_value=result)
    monkeypatch.setattr(health.celery_app.control, "ping", ping)
    if reply:
        health.Command().handle(service="worker")
    else:
        with pytest.raises(CommandError):
            health.Command().handle(service="worker")
    assert ping.call_args.kwargs["destination"] == ["worker@test-worker"]


@pytest.mark.parametrize("fault", [None, "pid", "permission", "schedule"])
def test_beat_requires_live_process_and_writable_schedule(
    dependency_clients, monkeypatch, fault
):
    monkeypatch.setattr(Path, "read_text", lambda *args, **kwargs: "23")
    kill = Mock(side_effect=ProcessLookupError if fault == "pid" else None)
    monkeypatch.setattr(health.os, "kill", kill)
    monkeypatch.setattr(health.os, "access", lambda *args: fault != "permission")
    monkeypatch.setattr(
        Path,
        "glob",
        lambda *args: [] if fault == "schedule" else [Mock(is_file=lambda: True)],
    )
    if fault is None:
        health.Command().handle(service="beat")
    else:
        with pytest.raises(CommandError):
            health.Command().handle(service="beat")


@pytest.fixture(scope="module")
def compose_configuration(tmp_path_factory):
    if shutil.which("docker") is None:
        pytest.skip("Docker Compose CLI не установлен")
    env_file = tmp_path_factory.mktemp("compose") / "synthetic.env"
    env_file.write_text("", encoding="utf-8")
    environment = {
        **os.environ,
        "DJANGO_SECRET_KEY": "synthetic-django-test-only",
        "POSTGRES_PASSWORD": "synthetic-postgres-test-only",
        "COINMARKETCAP_API_KEY": "synthetic-cmc-test-only",
        "COINGECKO_API_KEY": "",
        "POSTGRES_DB": "synthetic_db",
        "POSTGRES_USER": "synthetic_user",
        "DJANGO_ALLOWED_HOSTS": "localhost,127.0.0.1",
        "EXCHANGE_PROVIDER": "coingecko",
        "COMPOSE_PROJECT_NAME": "crypt12-static-test",
        "ELASTIC_PASSWORD": "synthetic-elastic-test-only",
        "KIBANA_PASSWORD": "synthetic-kibana-test-only",
        "LOGSTASH_PASSWORD": "synthetic-logstash-test-only",
    }
    result = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(env_file),
            "-f",
            str(ROOT / "compose.yaml"),
            "config",
            "--format",
            "json",
        ],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, "Статическая валидация Compose завершилась ошибкой"
    return json.loads(result.stdout)


def test_compose_keeps_private_services_and_persistent_data(compose_configuration):
    services = compose_configuration["services"]
    assert set(services) == {
        "db",
        "redis",
        "migrate",
        "web",
        "worker",
        "beat",
        "nginx",
        "prometheus",
        "grafana",
        "elasticsearch",
        "logstash",
        "kibana",
    }
    public = {"nginx": 80, "prometheus": 9090, "grafana": 3000, "kibana": 5601}
    for name, service in services.items():
        ports = service.get("ports", [])
        if name not in public:
            assert not ports
            continue
        (published,) = ports
        assert (
            published["host_ip"],
            str(published["published"]),
            published["target"],
        ) == ("127.0.0.1", str(public[name]), public[name])
    for name, target in (
        ("prometheus", "/prometheus"),
        ("grafana", "/var/lib/grafana"),
        ("elasticsearch", "/usr/share/elasticsearch/data"),
        ("logstash", "/usr/share/logstash/data"),
    ):
        service = services[name]
        assert service["healthcheck"]["test"]
        mounts = service["volumes"]
        assert any(m["type"] == "volume" and m["target"] == target for m in mounts)
        assert all(m["read_only"] for m in mounts if m["type"] == "bind")
    assert not services["prometheus"].get("depends_on")
    assert services["prometheus"]["image"] == "prom/prometheus:latest"
    assert services["grafana"]["image"] == "grafana/grafana:latest"
    assert services["kibana"]["healthcheck"]["test"]
    for service in ("elasticsearch", "logstash", "kibana"):
        assert services[service]["image"] == (
            f"docker.elastic.co/{service}/{service}:9.6.0"
        )
    for name in ("logstash", "kibana"):
        assert (
            services[name]["depends_on"]["elasticsearch"]["condition"]
            == "service_healthy"
        )
    for name in ("web", "worker", "beat", "migrate"):
        assert not {"elasticsearch", "logstash", "kibana"}.intersection(
            services[name]["depends_on"]
        )
        assert not any(
            key in services[name]["environment"]
            for key in ("ELASTIC_PASSWORD", "KIBANA_PASSWORD", "LOGSTASH_PASSWORD")
        )
    assert services["db"]["volumes"][0]["target"] == "/var/lib/postgresql"
    assert services["beat"]["volumes"][0]["type"] == "volume"
    assert services["beat"]["volumes"][0]["target"] == "/var/lib/celery"


def test_grafana_scheduler_supports_15_second_rule(compose_configuration):
    grafana = compose_configuration["services"]["grafana"]
    config = configparser.ConfigParser()
    mount = next(
        m for m in grafana["volumes"] if m["target"] == "/etc/grafana/grafana.ini"
    )
    config.read(mount["source"], encoding="utf-8")
    assert config.getboolean("feature_toggles", "configurableSchedulerTick")
    assert config["unified_alerting"]["scheduler_tick_interval"] == "15s"
    assert config["unified_alerting"]["min_interval"] == "15s"


def test_compose_preserves_web_cmd_and_gates_runtime(compose_configuration):
    services = compose_configuration["services"]
    assert services["web"].get("command") is None
    for name in ("web", "worker", "beat"):
        service = services[name]
        assert service["user"] == "app" and service["read_only"]
        assert (
            service["depends_on"]["migrate"]["condition"]
            == "service_completed_successfully"
        )
        assert service["depends_on"]["db"]["condition"] == "service_healthy"
        assert service["depends_on"]["redis"]["condition"] == "service_healthy"
        assert service["environment"]["POSTGRES_HOST"] == "db"
        assert service["environment"]["CELERY_BROKER_URL"] == "redis://redis:6379/0"
        assert service["environment"]["CELERY_RESULT_BACKEND"] == "redis://redis:6379/1"
        assert (
            service["environment"]["CELERY_SNAPSHOT_LOCK_URL"] == "redis://redis:6379/2"
        )
        assert (
            service["environment"]["DJANGO_THROTTLE_CACHE_URL"]
            == "redis://redis:6379/3"
        )
        assert (
            service["environment"]["DJANGO_ANALYTICS_CACHE_URL"]
            == "redis://redis:6379/4"
        )
    assert (
        services["migrate"]["environment"]["DJANGO_ANALYTICS_CACHE_URL"]
        == "redis://redis:6379/4"
    )
    assert services["migrate"]["restart"] == "no"
    assert "migrate" in services["migrate"]["command"]
    assert "container_name" in services["beat"]
