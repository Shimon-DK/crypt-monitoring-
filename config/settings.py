"""Django configuration, independent of the legacy CLI settings."""

import os
import re
import sys
from datetime import timedelta
from ipaddress import IPv6Address
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

from provider_factory import normalize_provider_name

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env", override=False)


def required_env(name):
    value = os.environ.get(name)
    if value is None or not value.strip():
        raise ImproperlyConfigured(f"Environment variable {name} is required.")
    return value


SECRET_KEY = required_env("DJANGO_SECRET_KEY")
debug_value = required_env("DJANGO_DEBUG").lower()
if debug_value not in {"true", "false"}:
    raise ImproperlyConfigured("DJANGO_DEBUG must be True or False.")
DEBUG = debug_value == "true"
DJANGO_ENVIRONMENT = os.environ.get("DJANGO_ENVIRONMENT", "development")


def allowed_hosts_from_env():
    hosts = os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
    hosts = [host.strip().lower() for host in hosts]
    label_pattern = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    for host in hosts:
        if host.startswith("[") and host.endswith("]"):
            try:
                if "%" in host:
                    raise ValueError
                IPv6Address(host[1:-1])
                continue
            except ValueError:
                pass
        domain = host.removeprefix(".").removesuffix(".")
        if (
            not domain
            or len(domain) > 253
            or any(
                re.fullmatch(label_pattern, label) is None
                for label in domain.split(".")
            )
        ):
            raise ImproperlyConfigured(
                "DJANGO_ALLOWED_HOSTS должен содержать имена хостов без схемы, "
                "порта и пути, разделённые запятыми; пустые значения и * запрещены."
            )
    return [host.removesuffix(".") for host in hosts]


ALLOWED_HOSTS = allowed_hosts_from_env()
_num_proxies = os.environ.get("DJANGO_NUM_PROXIES", "0").strip()
_max_digits = sys.get_int_max_str_digits()
if re.fullmatch(r"[0-9]+", _num_proxies) is None or 0 < _max_digits < len(_num_proxies):
    raise ImproperlyConfigured(
        "DJANGO_NUM_PROXIES должен быть целым неотрицательным числом."
    )
NUM_PROXIES = int(_num_proxies)

try:
    EXCHANGE_PROVIDER = normalize_provider_name(required_env("EXCHANGE_PROVIDER"))
except ValueError as exc:
    raise ImproperlyConfigured(
        "EXCHANGE_PROVIDER must be coingecko or coinmarketcap (alias: cmc)."
    ) from exc
COINMARKETCAP_API_KEY = os.environ.get("COINMARKETCAP_API_KEY")
COINGECKO_API_KEY = os.environ.get("COINGECKO_API_KEY")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "django_filters",
    "drf_spectacular",
    "drf_spectacular_sidecar",
    "crypto.apps.CryptoConfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "crypto.middleware.APIErrorResponseMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

TESTING = (
    "test" in sys.argv or "pytest" in sys.modules or "PYTEST_VERSION" in os.environ
)
DEBUG_TOOLBAR_ENABLED = (
    DEBUG
    and os.environ.get("DJANGO_DEBUG_TOOLBAR", "false").lower() == "true"
    and not TESTING
)
if DEBUG_TOOLBAR_ENABLED:
    INSTALLED_APPS.append("debug_toolbar")
    MIDDLEWARE.insert(2, "debug_toolbar.middleware.DebugToolbarMiddleware")
    INTERNAL_IPS = ["127.0.0.1", "::1"]
    DEBUG_TOOLBAR_CONFIG = {"TOOLBAR_STORE_CLASS": "debug_toolbar.store.MemoryStore"}

PROMETHEUS_ENABLED = os.environ.get("PROMETHEUS_ENABLED", "").lower() == "true"
if PROMETHEUS_ENABLED:
    INSTALLED_APPS.append("django_prometheus")
    MIDDLEWARE.insert(0, "django_prometheus.middleware.PrometheusBeforeMiddleware")
    MIDDLEWARE.append("crypto.metrics.PrometheusAfterMiddleware")
    PROMETHEUS_EXPORT_MIGRATIONS = False

ROOT_URLCONF = "config.urls"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]
WSGI_APPLICATION = "config.wsgi.application"

# Пересылаем только события приложения и уже обработанные ошибки CRYPT-11.
LOGSTASH_ENABLED = os.environ.get("LOGSTASH_ENABLED", "").lower() == "true"
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "safe_api_errors": {"()": "crypto.api_logging.SafeAPIErrorFilter"},
    },
    "formatters": {
        "event": {"()": "crypto.events.EventFormatter"},
        "api_error": {
            "format": "{levelname} {name}: {message}",
            "style": "{",
        },
    },
    "handlers": {
        "events": {
            "class": "crypto.logstash.LogstashHandler"
            if LOGSTASH_ENABLED
            else "logging.StreamHandler",
            "formatter": "event",
        },
        "api_error_console": {
            "class": "logging.StreamHandler",
            "level": "WARNING",
            "formatter": "api_error",
        },
        "django_security": {
            "class": "crypto.api_logging.DjangoSecurityHandler",
            "filters": ["safe_api_errors"],
        },
    },
    "loggers": {
        "crypto.events": {
            "handlers": ["events"],
            "level": "INFO",
            "propagate": False,
        },
        "django.request": {
            "filters": ["safe_api_errors"],
        },
        "django.security": {
            # Logger filters do not run for records propagated by descendants.
            # The handler filters API records and forwards all others to Django.
            "handlers": ["django_security"],
            "propagate": False,
        },
        "crypto.api.errors": {
            "handlers": ["api_error_console", "events"]
            if LOGSTASH_ENABLED
            else ["api_error_console"],
            "level": "WARNING",
            # Independent of DEBUG; no propagation into Django/email/root handlers.
            "propagate": False,
        },
    },
}

DATABASES = {
    "default": {
        "ENGINE": (
            "django_prometheus.db.backends.postgresql"
            if PROMETHEUS_ENABLED
            else "django.db.backends.postgresql"
        ),
        "NAME": required_env("POSTGRES_DB"),
        "USER": required_env("POSTGRES_USER"),
        "PASSWORD": required_env("POSTGRES_PASSWORD"),
        "HOST": required_env("POSTGRES_HOST"),
        "PORT": required_env("POSTGRES_PORT"),
    },
}

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": (
            "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"
        )
    },
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": (
            "django.contrib.staticfiles.storage.StaticFilesStorage"
            if DEBUG
            else "whitenoise.storage.CompressedManifestStaticFilesStorage"
        ),
    },
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        # Отдельная БД и префикс не затрагивают очереди и результаты Celery.
        "LOCATION": os.environ.get(
            "DJANGO_THROTTLE_CACHE_URL", "redis://127.0.0.1:6379/3"
        ),
        "KEY_PREFIX": "crypt-monitoring:api",
        "OPTIONS": {
            "SOCKET_CONNECT_TIMEOUT": 2,
            "SOCKET_TIMEOUT": 3,
            "IGNORE_EXCEPTIONS": False,
            # Сохраняем протокол встроенного Django RedisCache.
            "PICKLE_VERSION": -1,
        },
    },
    "analytics": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": os.environ.get(
            "DJANGO_ANALYTICS_CACHE_URL", "redis://127.0.0.1:6379/4"
        ),
        "KEY_PREFIX": "crypt-monitoring:analytics",
        "OPTIONS": {
            "SOCKET_CONNECT_TIMEOUT": 2,
            "SOCKET_TIMEOUT": 3,
            "IGNORE_EXCEPTIONS": True,
        },
    },
}

CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL", "redis://127.0.0.1:6379/0")
CELERY_RESULT_BACKEND = os.environ.get(
    "CELERY_RESULT_BACKEND", "redis://127.0.0.1:6379/1"
)
CELERY_TIMEZONE = TIME_ZONE
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_BROKER_CONNECTION_TIMEOUT = 2
CELERY_BROKER_CONNECTION_MAX_RETRIES = 3
CELERY_TASK_PUBLISH_RETRY_POLICY = {
    "max_retries": 1,
    "interval_start": 0.2,
    "interval_step": 0,
    "interval_max": 0.2,
}
CELERY_BROKER_TRANSPORT_OPTIONS = {
    "socket_connect_timeout": 2,
    "socket_timeout": 3,
    "retry_on_timeout": False,
    **CELERY_TASK_PUBLISH_RETRY_POLICY,
}
CELERY_REDIS_SOCKET_CONNECT_TIMEOUT = 2
CELERY_REDIS_SOCKET_TIMEOUT = 3
CELERY_REDIS_RETRY_ON_TIMEOUT = False
CELERY_RESULT_BACKEND_TRANSPORT_OPTIONS = {
    "retry_policy": CELERY_TASK_PUBLISH_RETRY_POLICY.copy(),
}
CELERY_SNAPSHOT_LOCK_URL = os.environ.get("CELERY_SNAPSHOT_LOCK_URL", CELERY_BROKER_URL)
CELERY_SNAPSHOT_LOCK_TTL = 300
CELERY_SNAPSHOT_LOCK_RENEW_INTERVAL = 30

try:
    _snapshot_interval = timedelta(
        seconds=float(os.environ.get("CELERY_SNAPSHOT_INTERVAL_SECONDS", "1200"))
    )
    if _snapshot_interval <= timedelta(0):
        raise ValueError
except (ValueError, OverflowError):
    raise ImproperlyConfigured(
        "CELERY_SNAPSHOT_INTERVAL_SECONDS должен задавать положительный интервал "
        "в секундах."
    ) from None

CELERY_BEAT_SCHEDULER = "celery.beat:PersistentScheduler"
CELERY_BEAT_SCHEDULE = {
    "collect-snapshot": {
        "task": "crypto.tasks.collect_snapshot",
        "schedule": _snapshot_interval,
        "kwargs": {"source": "cmc", "top": 3},
    },
}

REST_FRAMEWORK = {
    "EXCEPTION_HANDLER": "crypto.exceptions.api_exception_handler",
    "DEFAULT_VERSIONING_CLASS": "rest_framework.versioning.URLPathVersioning",
    "DEFAULT_VERSION": "v1",
    "ALLOWED_VERSIONS": ("v1",),
    "VERSION_PARAM": "version",
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_FILTER_BACKENDS": ["django_filters.rest_framework.DjangoFilterBackend"],
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.AnonRateThrottle",
        "crypto.throttling.UserRateThrottle",
        "crypto.throttling.AdminRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "anon": "5/min",
        "user": "100/min",
        "admin": "1000/min",
    },
    # По умолчанию не доверяем X-Forwarded-For от произвольного клиента.
    "NUM_PROXIES": NUM_PROXIES,
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework_simplejwt.authentication.JWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
        "rest_framework.authentication.BasicAuthentication",
    ],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 10,
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=5),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=1),
    "ROTATE_REFRESH_TOKENS": False,
    "BLACKLIST_AFTER_ROTATION": False,
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Crypt Monitoring API",
    "VERSION": "0.1.0",
    "DESCRIPTION": (
        "Снимки рынка, история монет, личный watchlist и фоновые задачи. "
        "Получите access через /api/v1/token/ и вставьте его в Authorize (jwtAuth) "
        "без префикса Bearer. Refresh используется только в /api/v1/token/refresh/. "
        "Все примеры вымышленные и не содержат действующих токенов."
    ),
    "COMPONENT_SPLIT_REQUEST": True,
    "SERVE_INCLUDE_SCHEMA": False,
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "SWAGGER_UI_SETTINGS": {
        "deepLinking": True,
        "persistAuthorization": False,
        "validatorUrl": None,
    },
}
