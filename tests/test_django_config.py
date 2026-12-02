import runpy
import secrets
import sys
from importlib import import_module
from pathlib import Path

import pytest
from django.apps import apps
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.handlers.asgi import ASGIHandler
from django.core.handlers.wsgi import WSGIHandler
from django.db import connection
from django.urls import resolve, reverse
from rest_framework.pagination import PageNumberPagination
from rest_framework.settings import api_settings

SETTINGS_FILE = Path(__file__).resolve().parents[1] / "config" / "settings.py"
REQUIRED_VARIABLES = (
    "POSTGRES_DB",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "DJANGO_SECRET_KEY",
    "DJANGO_DEBUG",
    "EXCHANGE_PROVIDER",
)


@pytest.fixture
def settings_environment(monkeypatch):
    values = {
        "POSTGRES_DB": "config_test",
        "POSTGRES_USER": "config_test_user",
        "POSTGRES_PASSWORD": secrets.token_urlsafe(32),
        "POSTGRES_HOST": "localhost",
        "POSTGRES_PORT": "5432",
        "DJANGO_SECRET_KEY": secrets.token_urlsafe(64),
        "DJANGO_DEBUG": "False",
        "EXCHANGE_PROVIDER": "coingecko",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args, **kwargs: False)
    return values


def test_postgresql_environment_mapping(settings_environment):
    configured = runpy.run_path(str(SETTINGS_FILE))
    database = configured["DATABASES"]["default"]

    assert database["ENGINE"] == "django.db.backends.postgresql"
    for key, variable in (
        ("NAME", "POSTGRES_DB"),
        ("USER", "POSTGRES_USER"),
        ("PASSWORD", "POSTGRES_PASSWORD"),
        ("HOST", "POSTGRES_HOST"),
        ("PORT", "POSTGRES_PORT"),
    ):
        # Boolean comparisons keep generated credentials out of assertion output.
        assert bool(database[key] == settings_environment[variable])
    assert bool(configured["SECRET_KEY"] == settings_environment["DJANGO_SECRET_KEY"])


@pytest.mark.parametrize("override", [False, True])
def test_cache_aliases_are_separate_and_have_bounded_timeouts(
    settings_environment, monkeypatch, override
):
    for variable, number in (
        ("DJANGO_THROTTLE_CACHE_URL", 3),
        ("DJANGO_ANALYTICS_CACHE_URL", 4),
    ):
        monkeypatch.delenv(variable, raising=False)
        if override:
            monkeypatch.setenv(variable, f"redis://127.0.0.1:16379/{number}")
    configured = runpy.run_path(str(SETTINGS_FILE))
    for alias, number, prefix in (
        ("default", 3, "crypt-monitoring:api"),
        ("analytics", 4, "crypt-monitoring:analytics"),
    ):
        cache = configured["CACHES"][alias]
        assert cache["BACKEND"] == "django_redis.cache.RedisCache"
        port = 16379 if override else 6379
        assert cache["LOCATION"] == f"redis://127.0.0.1:{port}/{number}"
        assert cache["KEY_PREFIX"] == prefix
        assert cache["OPTIONS"]["SOCKET_CONNECT_TIMEOUT"] == 2
        assert cache["OPTIONS"]["SOCKET_TIMEOUT"] == 3
        assert cache["OPTIONS"]["IGNORE_EXCEPTIONS"] is (alias == "analytics")
    assert configured["CACHES"]["default"]["OPTIONS"]["PICKLE_VERSION"] == -1
    assert "DJANGO_REDIS_IGNORE_EXCEPTIONS" not in configured
    assert configured["REST_FRAMEWORK"]["DEFAULT_THROTTLE_RATES"]["anon"] == "5/min"


@pytest.mark.parametrize("name", REQUIRED_VARIABLES)
@pytest.mark.parametrize("value", [None, "", "   "])
def test_missing_configuration_fails_without_fallback(
    settings_environment, monkeypatch, name, value
):
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)

    with pytest.raises(ImproperlyConfigured, match=name):
        runpy.run_path(str(SETTINGS_FILE))


@pytest.mark.parametrize(
    ("value", "expected"), [("True", True), ("False", False), ("FALSE", False)]
)
def test_debug_parses_explicit_boolean(
    settings_environment, monkeypatch, value, expected
):
    monkeypatch.setenv("DJANGO_DEBUG", value)

    configured = runpy.run_path(str(SETTINGS_FILE))

    assert configured["DEBUG"] is expected


def test_debug_rejects_invalid_value(settings_environment, monkeypatch):
    monkeypatch.setenv("DJANGO_DEBUG", "invalid")

    with pytest.raises(
        ImproperlyConfigured, match="DJANGO_DEBUG must be True or False"
    ):
        runpy.run_path(str(SETTINGS_FILE))


def test_dotenv_loading_is_independent_of_cwd_and_legacy_settings(
    tmp_path, monkeypatch
):
    project_root = tmp_path / "project"
    config_dir = project_root / "config"
    config_dir.mkdir(parents=True)
    settings_file = config_dir / "settings.py"
    settings_file.write_bytes(SETTINGS_FILE.read_bytes())
    values = {name: secrets.token_urlsafe(32) for name in REQUIRED_VARIABLES}
    values.update(
        POSTGRES_HOST="localhost",
        POSTGRES_PORT="5432",
        DJANGO_DEBUG="False",
        EXCHANGE_PROVIDER="coingecko",
    )
    (project_root / ".env").write_text(
        "\n".join(f"{name}={value}" for name, value in values.items()), encoding="utf-8"
    )
    for name in REQUIRED_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("POSTGRES_DB", "environment_takes_precedence")
    # Block imports even if the legacy settings module was already cached.
    monkeypatch.setitem(sys.modules, "settings", None)
    monkeypatch.chdir(tmp_path)

    configured = runpy.run_path(str(settings_file))

    assert configured["BASE_DIR"] == project_root
    database = configured["DATABASES"]["default"]
    assert database["NAME"] == "environment_takes_precedence"
    assert bool(database["PASSWORD"] == values["POSTGRES_PASSWORD"])
    assert bool(configured["SECRET_KEY"] == values["DJANGO_SECRET_KEY"])
    assert configured["DEBUG"] is False


def test_pytest_uses_django_app_and_postgresql_settings():
    assert settings.SETTINGS_MODULE == "config.settings"
    assert apps.get_app_config("crypto").name == "crypto"
    assert connection.vendor == "postgresql"
    assert settings.USE_TZ is True
    assert settings.TIME_ZONE == "UTC"


def test_admin_route_resolves():
    assert reverse("admin:index") == "/admin/"
    assert resolve("/admin/").view_name == "admin:index"


def test_rest_framework_is_installed_and_registered():
    assert "rest_framework" in settings.INSTALLED_APPS
    module = apps.get_app_config("rest_framework").module
    assert module is not None
    assert module.__name__ == "rest_framework"


def test_global_drf_pagination_uses_ten_items_per_page():
    assert api_settings.DEFAULT_PAGINATION_CLASS is PageNumberPagination
    assert api_settings.PAGE_SIZE == 10
    pagination_class = api_settings.DEFAULT_PAGINATION_CLASS
    assert isinstance(pagination_class, type)
    assert pagination_class().page_size == 10


@pytest.mark.parametrize(
    ("module_name", "handler"),
    [("config.asgi", ASGIHandler), ("config.wsgi", WSGIHandler)],
)
def test_django_server_entry_points_load(module_name, handler):
    assert isinstance(import_module(module_name).application, handler)


@pytest.mark.parametrize(
    "value, expected",
    [
        ("coingecko", "coingecko"),
        ("coinmarketcap", "coinmarketcap"),
        ("cmc", "coinmarketcap"),
        (" CoinMarketCap ", "coinmarketcap"),
    ],
)
def test_exchange_provider_is_loaded_from_environment(
    settings_environment, monkeypatch, value, expected
):
    monkeypatch.setenv("EXCHANGE_PROVIDER", value)

    configured = runpy.run_path(str(SETTINGS_FILE))

    assert configured["EXCHANGE_PROVIDER"] == expected


def test_unknown_exchange_provider_has_no_fallback(settings_environment, monkeypatch):
    monkeypatch.setenv("EXCHANGE_PROVIDER", "unknown")

    with pytest.raises(ImproperlyConfigured, match="EXCHANGE_PROVIDER"):
        runpy.run_path(str(SETTINGS_FILE))


def test_provider_credentials_are_loaded_into_django_settings(
    settings_environment, monkeypatch
):
    monkeypatch.setenv("COINMARKETCAP_API_KEY", "test-cmc-key")
    monkeypatch.setenv("COINGECKO_API_KEY", "test-demo-key")

    configured = runpy.run_path(str(SETTINGS_FILE))

    assert configured["COINMARKETCAP_API_KEY"] == "test-cmc-key"
    assert configured["COINGECKO_API_KEY"] == "test-demo-key"
