import sqlite3
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest
from django.conf import settings
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse

from collection import CryptoCollection
from models import CryptoAsset
from test_support.isolation import clear_test_cache


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    # Новые тесты без метки всё равно выполняются в группе Integration tests.
    unit_modules = {
        "test_collection.py",
        "test_models.py",
        "test_outputs.py",
        "test_provider_factory.py",
        "test_provider_symbols.py",
        "test_providers.py",
        "test_retry.py",
        "test_service.py",
        "test_settings.py",
    }
    test_root = Path(__file__).parent
    for item in items:
        if item.path.parent == test_root and item.path.name in unit_modules:
            item.add_marker(pytest.mark.unit)


@pytest.fixture
def api_url():
    def resolve_api_url(name, **kwargs):
        return reverse(name, kwargs={"version": "v1", **kwargs})

    return resolve_api_url


@pytest.fixture(scope="session", autouse=True)
def collected_static_files(tmp_path_factory):
    # Production manifest is needed by Swagger templates even without a web server.
    root = tmp_path_factory.mktemp("staticfiles")
    # UserSettingsHolder otherwise hides SETTINGS_MODULE for the entire session.
    with override_settings(STATIC_ROOT=root, SETTINGS_MODULE=settings.SETTINGS_MODULE):
        call_command("collectstatic", interactive=False, verbosity=0)
        yield root


@pytest.fixture(autouse=True)
def reset_throttle_cache(isolated_services):
    # Обе БД принадлежат только runner; рабочие адреса отклоняем до очистки.
    for alias in ("default", "analytics"):
        clear_test_cache(alias)


@pytest.fixture
def settings_environment(monkeypatch):
    values = {
        "DJANGO_SECRET_KEY": "celery-config-test",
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


@pytest.fixture
def snapshot_lease(monkeypatch):
    lease = Mock(acquired=True)
    monkeypatch.setattr("crypto.tasks.SnapshotLock", lambda: nullcontext(lease))
    return lease


@pytest.fixture(autouse=True)
def block_external_http(monkeypatch):
    def reject_request(*args, **kwargs):
        raise AssertionError("Реальные HTTP-запросы запрещены в тестах")

    monkeypatch.setattr("requests.sessions.Session.request", reject_request)


@pytest.fixture
def asset_factory():
    def create_asset(**overrides):
        values = {
            "name": "Bitcoin",
            "symbol": "BTC",
            "change_24h": 5.5,
            "total_volume": 1_000,
            "market_cap": 10_000,
            "price": 100.0,
        }
        values.update(overrides)
        # Фабрика намеренно принимает неверные типы для негативных тестов модели.
        return CryptoAsset(**values)  # type: ignore[arg-type]

    return create_asset


@pytest.fixture
def assets(asset_factory):
    return [
        asset_factory(),
        asset_factory(
            name="Ethereum",
            symbol="ETH",
            change_24h=-2.0,
            total_volume=3_000,
            market_cap=8_000,
            price=80.0,
        ),
        asset_factory(
            name="Solana",
            symbol="SOL",
            change_24h=1.25,
            total_volume=2_000,
            market_cap=6_000,
            price=60.0,
        ),
        asset_factory(
            name="Dogecoin",
            symbol="DOGE",
            change_24h=-7.5,
            total_volume=500,
            market_cap=1_000,
            price=10.0,
        ),
    ]


@pytest.fixture
def collection(assets):
    return CryptoCollection(assets)


@pytest.fixture
def report_results():
    return {
        "generated_at": "2026-09-21 12:00:00",
        "coins": [
            {
                "name": "Биткоин",
                "symbol": "BTC",
                "change_24h": 5.5,
                "total_volume": 1_000,
                "market_cap": 10_000,
                "price": 100.0,
            },
            {
                "name": "Ethereum",
                "symbol": "ETH",
                "change_24h": -2.0,
                "total_volume": 3_000,
                "market_cap": 8_000,
                "price": 80.0,
            },
            {
                "name": "Solana",
                "symbol": "SOL",
                "change_24h": 1.25,
                "total_volume": 2_000,
                "market_cap": 6_000,
                "price": 60.0,
            },
            {
                "name": "Dogecoin",
                "symbol": "DOGE",
                "change_24h": -7.5,
                "total_volume": 500,
                "market_cap": 1_000,
                "price": 10.0,
            },
        ],
        "total_coins_analyzed": 4,
        "total_market_cap_usd": 25_000,
        "top_gainers": [
            {"name": "Биткоин", "symbol": "BTC", "change_24h": 5.5},
            {"name": "Solana", "symbol": "SOL", "change_24h": 1.25},
        ],
        "top_losers": [
            {"name": "Dogecoin", "symbol": "DOGE", "change_24h": -7.5},
            {"name": "Ethereum", "symbol": "ETH", "change_24h": -2.0},
        ],
        "highest_volume": {
            "name": "Ethereum",
            "symbol": "ETH",
            "volume_usd": 3_000,
        },
    }


@pytest.fixture
def sqlite_connection():
    connection = sqlite3.connect(":memory:")
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture
def coingecko_api_response():
    return [
        {
            "name": "Bitcoin",
            "symbol": "btc",
            "price_change_percentage_24h": 4.5,
            "total_volume": 1_000,
            "market_cap": 10_000,
            "current_price": 100.0,
        },
        {
            "name": "Ethereum",
            "symbol": "eth",
            "price_change_percentage_24h": -2.0,
            "total_volume": 2_000,
            "market_cap": 8_000,
            "current_price": 80.0,
        },
        {
            "name": "FreshCoin",
            "symbol": "fresh",
            "price_change_percentage_24h": None,
            "total_volume": 100,
            "market_cap": 500,
            "current_price": 5.0,
        },
    ]


@pytest.fixture
def coinmarketcap_api_response():
    return {
        "data": [
            {
                "name": "Bitcoin",
                "symbol": "BTC",
                "quote": {
                    "USD": {
                        "percent_change_24h": 4.5,
                        "volume_24h": 1_000,
                        "market_cap": 10_000,
                        "price": 100.0,
                    }
                },
            },
            {
                "name": "Ethereum",
                "symbol": "ETH",
                "quote": {
                    "USD": {
                        "percent_change_24h": -2.0,
                        "volume_24h": 2_000,
                        "market_cap": 8_000,
                        "price": 80.0,
                    }
                },
            },
            {
                "name": "FreshCoin",
                "symbol": "FRESH",
                "quote": {
                    "USD": {
                        "percent_change_24h": None,
                        "volume_24h": 100,
                        "market_cap": 500,
                        "price": 5.0,
                    }
                },
            },
        ]
    }
