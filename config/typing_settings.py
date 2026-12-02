"""Загружает настройки для mypy без .env и рабочих сервисов."""

import os
from pathlib import Path
from runpy import run_path
from typing import TYPE_CHECKING
from unittest.mock import patch

if TYPE_CHECKING:
    # Статический экспорт соответствует настройкам, загруженным ниже без .env.
    from .settings import *  # noqa: F403

# Повторно используем настройки проекта с полностью изолированным окружением.
with (
    patch("dotenv.load_dotenv", return_value=False),
    patch.dict(
        os.environ,
        {
            "DJANGO_SECRET_KEY": "typing-only-key",
            "DJANGO_DEBUG": "False",
            "EXCHANGE_PROVIDER": "coingecko",
            "POSTGRES_DB": "typing_only",
            "POSTGRES_USER": "unused",
            "POSTGRES_PASSWORD": "unused",
            "POSTGRES_HOST": "127.0.0.1",
            "POSTGRES_PORT": "1",
            "CELERY_BROKER_URL": "memory://",
            "CELERY_RESULT_BACKEND": "cache+memory://",
            "CELERY_SNAPSHOT_LOCK_URL": "redis://127.0.0.1:1/0",
            "DJANGO_THROTTLE_CACHE_URL": "redis://127.0.0.1:1/3",
            "DJANGO_ANALYTICS_CACHE_URL": "redis://127.0.0.1:1/4",
        },
        clear=True,
    ),
):
    globals().update(
        (name, value)
        for name, value in run_path(
            str(Path(__file__).with_name("settings.py"))
        ).items()
        if name.isupper()
    )
