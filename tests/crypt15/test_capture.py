import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent


def test_capture_initializes_django_before_importing_models():
    source = dedent(
        """
        import sys
        from pathlib import Path
        from unittest.mock import patch

        sys.path.insert(0, ".")
        from django.apps import apps
        from tools.crypt15 import capture

        class GuardReached(Exception):
            pass

        def verify_initialized(connection, mode):
            assert apps.ready
            assert mode == "source"
            raise GuardReached

        try:
            with patch.object(capture, "require_owned", verify_initialized):
                capture.run(Path("unused"))
        except GuardReached:
            sys.exit(0)
        raise AssertionError("Проверка допуска к БД не была вызвана")
        """
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", source],
        cwd=Path(__file__).resolve().parents[2],
        env={
            **os.environ,
            "DJANGO_SECRET_KEY": "synthetic-capture-test",
            "DJANGO_DEBUG": "False",
            "EXCHANGE_PROVIDER": "coingecko",
            "POSTGRES_DB": "crypt15_capture_test",
            "POSTGRES_USER": "crypt15_test",
            "POSTGRES_PASSWORD": "synthetic-capture-test",
            "POSTGRES_HOST": "crypt15-no-server",
            "POSTGRES_PORT": "5432",
            "DJANGO_THROTTLE_CACHE_URL": "redis://crypt15-no-server:6379/3",
            "DJANGO_ANALYTICS_CACHE_URL": "redis://crypt15-no-server:6379/4",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
