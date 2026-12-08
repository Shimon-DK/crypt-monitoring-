"""Загрузка штатных настроек для стенда без доступа к корневому .env."""

from typing import cast
from unittest.mock import patch

from tools.crypt15.guard import required, validate_endpoints

validate_endpoints(
    {"NAME": required("POSTGRES_DB"), "HOST": required("POSTGRES_HOST")},
    (required("DJANGO_THROTTLE_CACHE_URL"), required("DJANGO_ANALYTICS_CACHE_URL")),
)

with patch("dotenv.load_dotenv", return_value=False):
    from config import settings as project_settings

for setting in dir(project_settings):
    if setting.isupper():
        globals()[setting] = getattr(project_settings, setting)

ALLOWED_HOSTS = ["127.0.0.1"]
DEBUG_TOOLBAR_ENABLED = False
MIDDLEWARE = [
    middleware
    for middleware in project_settings.MIDDLEWARE
    if not middleware.startswith("debug_toolbar.")
]
LOGGING = project_settings.LOGGING.copy()
LOGGING["loggers"] = {
    **cast(dict[str, dict[str, object]], project_settings.LOGGING["loggers"]),
    "django.db.backends": {"handlers": [], "propagate": False},
}
