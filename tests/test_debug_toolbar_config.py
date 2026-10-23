import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from django.apps import apps
from django.conf import settings
from django.urls import NoReverseMatch, reverse


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("flag", [None, "false", "true"])
@pytest.mark.parametrize("test_mode", ["none", "pytest_env", "pytest_module", "django"])
def test_toolbar_is_only_loaded_in_explicit_local_debug_mode(debug, flag, test_mode):
    # Отдельные процессы проверяют настройки запуска без реестра приложений pytest.
    environment = os.environ.copy()
    environment.update(
        DJANGO_SETTINGS_MODULE="config.settings",
        DJANGO_DEBUG=str(debug),
        POSTGRES_DB="test_crypt_monitoring",
        TOOLBAR_TEST_MODE=test_mode,
        PYTHON_DOTENV_DISABLED="1",
    )
    environment.pop("PYTEST_VERSION", None)
    environment.pop("DJANGO_DEBUG_TOOLBAR", None)
    if flag is not None:
        environment["DJANGO_DEBUG_TOOLBAR"] = flag
    script = """
import json, os, sys, types
mode = os.environ['TOOLBAR_TEST_MODE']
if mode == 'pytest_env':
    os.environ['PYTEST_VERSION'] = 'test'
elif mode == 'pytest_module':
    sys.modules['pytest'] = types.ModuleType('pytest')
elif mode == 'django':
    sys.argv.append('test')
from django.db import connection
def reject_sql(*args, **kwargs):
    raise AssertionError('Configuration check must not execute SQL')
with connection.execute_wrapper(reject_sql):
    import django
    django.setup()
    from django.conf import settings
    from django.urls import NoReverseMatch, reverse
    try:
        url = reverse('djdt:render_panel')
    except NoReverseMatch:
        url = None
    print(json.dumps({
        'enabled': settings.DEBUG_TOOLBAR_ENABLED,
        'app': 'debug_toolbar' in settings.INSTALLED_APPS,
        'middleware': (
            'debug_toolbar.middleware.DebugToolbarMiddleware' in settings.MIDDLEWARE
        ),
        'middleware_position': (
            settings.MIDDLEWARE.index('debug_toolbar.middleware.DebugToolbarMiddleware')
            if settings.DEBUG_TOOLBAR_ENABLED else None
        ),
        'url': url,
        'imported': any(
            name == 'debug_toolbar' or name.startswith('debug_toolbar.')
            for name in sys.modules
        ),
        'internal_ips': settings.INTERNAL_IPS,
        'store': getattr(settings, 'DEBUG_TOOLBAR_CONFIG', {}).get(
            'TOOLBAR_STORE_CLASS'
        ),
    }))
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
    # Не выводим диагностику дочернего процесса: она может содержать данные окружения.
    assert bool(result.returncode == 0), "Configuration subprocess failed"
    data = json.loads(result.stdout)
    enabled = debug and flag == "true" and test_mode == "none"
    assert data["enabled"] is enabled
    assert data["app"] is enabled
    assert data["middleware"] is enabled
    assert data["imported"] is enabled
    if enabled:
        assert data["url"].startswith("/__debug__/")
        assert data["middleware_position"] == 2
        assert set(data["internal_ips"]) == {"127.0.0.1", "::1"}
        assert data["store"] == "debug_toolbar.store.MemoryStore"
    else:
        assert data["url"] is None
        assert data["middleware_position"] is None
        assert data["store"] is None


def test_toolbar_is_absent_from_actual_pytest_configuration():
    assert settings.TESTING is True
    assert settings.DEBUG_TOOLBAR_ENABLED is False
    assert not apps.is_installed("debug_toolbar")
    assert "debug_toolbar.middleware.DebugToolbarMiddleware" not in settings.MIDDLEWARE
    with pytest.raises(NoReverseMatch):
        reverse("djdt:render_panel")
