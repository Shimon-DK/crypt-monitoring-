"""Защита подключений до загрузки Django и подготовки тестовой БД."""

import os

import pytest

from test_support.isolation import (
    IsolationError,
    guard_connections,
    require_environment,
)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_load_initial_conftests(early_config, parser, args):
    guard = guard_connections()
    guard.__enter__()
    early_config.add_cleanup(lambda: guard.__exit__(None, None, None))
    result = yield
    return result


@pytest.fixture(scope="session")
def isolated_services():
    try:
        environment = require_environment()
    except IsolationError:
        pytest.skip("Для DB-тестов требуется tools/run_isolated_tests.py")
    environment.verify()
    environment.validate_settings()
    return environment


@pytest.fixture(scope="session")
def django_db_modify_db_settings(isolated_services):
    # Эта зависимость выполняется до штатного django_db_setup.
    isolated_services.validate_settings()


@pytest.fixture
def isolated_redis_url(isolated_services):
    url = os.environ.get("CRYPT9_TEST_REDIS_URL")
    isolated_services.validate_redis_url(url)
    return url
