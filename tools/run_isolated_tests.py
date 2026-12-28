"""Запускает весь pytest на собственных временных PostgreSQL и Redis."""

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from test_support.isolation import guard_connections, isolated_services


def main():
    import pytest
    from dotenv import load_dotenv

    def load_test_dotenv(path=None, *args, **kwargs):
        if path is None or Path(path).resolve() == ROOT / ".env":
            return False
        return load_dotenv(path, *args, **kwargs)

    os.chdir(ROOT)
    with (
        isolated_services() as environment,
        tempfile.TemporaryDirectory(prefix="crypt9-pytest-") as scratch,
    ):
        environment.verify()
        print("Подтверждены собственные временные PostgreSQL и Redis", flush=True)
        # CI сохраняет данные двух прогонов для последующего объединения.
        coverage_file = os.environ.get("CRYPT_TEST_COVERAGE_FILE") or str(
            Path(scratch) / ".coverage"
        )
        with (
            patch("dotenv.load_dotenv", load_test_dotenv),
            patch.dict(
                os.environ,
                {
                    "COVERAGE_FILE": coverage_file,
                    "PYTHONDONTWRITEBYTECODE": "1",
                },
            ),
            guard_connections(),
        ):
            from django.core.management import call_command

            result = pytest.main(
                [
                    *(sys.argv[1:] or ["tests"]),
                    "-p",
                    "no:cacheprovider",
                    "--basetemp=" + str(Path(scratch) / "pytest"),
                ]
            )
            call_command("check")
    print("Временные контейнеры и сеть удалены", flush=True)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
