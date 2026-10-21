import os
import subprocess
import sys
from pathlib import Path


def test_typing_settings_do_not_read_dotenv_or_connect():
    environment = {
        name: value
        for name, value in os.environ.items()
        if name.upper()
        in {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "__PYVENV_LAUNCHER__"}
    }
    environment["DJANGO_SETTINGS_MODULE"] = "config.typing_settings"
    environment["DJANGO_DEBUG"] = "invalid-parent-value"
    script = """
import builtins
import os
from pathlib import Path
from unittest.mock import patch

original_open = builtins.open

def checked_open(file, *args, **kwargs):
    if isinstance(file, (str, os.PathLike)) and Path(file).name == '.env':
        raise AssertionError('Чтение .env запрещено')
    return original_open(file, *args, **kwargs)

with (
    patch('builtins.open', checked_open),
    patch('psycopg2.connect', side_effect=AssertionError('БД запрещена')),
    patch('socket.socket.connect', side_effect=AssertionError('Сеть запрещена')),
    patch('requests.sessions.Session.request',
          side_effect=AssertionError('HTTP запрещен')),
):
    import django
    django.setup()
    from django.conf import settings
    from crypto.models import CoinPrice, Snapshot, WatchlistItem
    assert settings.DEBUG is False
    assert settings.DATABASES['default']['PORT'] == '1'
    assert settings.CELERY_BROKER_URL == 'memory://'
    assert os.environ['DJANGO_DEBUG'] == 'invalid-parent-value'
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        env=environment,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, "Безопасная загрузка настроек не подтверждена"
