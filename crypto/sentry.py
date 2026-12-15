"""В Sentry попадают только исключения и разрешённые диагностические поля."""

import logging
import os
from contextlib import contextmanager, suppress

import sentry_sdk
from django.conf import settings
from django.http import Http404
from rest_framework.exceptions import NotFound, Throttled

from .events import _MESSAGES

TEST_MESSAGE = "CRYPT-17 Sentry test error"
FLUSH_TIMEOUT = 2


def _breadcrumb(crumb, hint):
    category = crumb.get("category")
    if category == "crypto.api.errors":
        message = "api_error"
    elif category == "crypto.events" and crumb.get("message") in _MESSAGES:
        message = crumb["message"]
    else:
        return None
    return {"category": category, "message": message, "timestamp": crumb["timestamp"]}


def _before_send(event, hint):
    # Даже текст исключения и строки исходника могут содержать секреты.
    values = event.get("exception", {}).get("values", [])
    if not values:
        return None
    for error in values:
        frames = error.get("stacktrace", {}).get("frames", [])
        mechanism = error.get("mechanism", {})
        clean = {k: error[k] for k in ("type", "module") if k in error}
        clean["value"] = (
            TEST_MESSAGE if error.get("value") == TEST_MESSAGE else "[omitted]"
        )
        clean["mechanism"] = {
            k: mechanism[k] for k in ("type", "handled") if k in mechanism
        }
        if frames:
            fields = ("filename", "module", "function", "lineno", "in_app")
            clean["stacktrace"] = {
                "frames": [{k: f[k] for k in fields if k in f} for f in frames]
            }
        error.clear()
        error.update(clean)

    keys = ("event_id", "timestamp", "platform", "environment", "level", "breadcrumbs")
    result = {k: event[k] for k in keys if k in event}
    result["exception"] = {"values": values}
    user_id = event.get("user", {}).get("id")
    if isinstance(user_id, str) and user_id.isdecimal():
        result["user"] = {"id": user_id}
    return result


def initialize() -> None:
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if (
        settings.DJANGO_ENVIRONMENT != "production"
        or not dsn
        or settings.TESTING
        or os.environ.get("CI")
    ):
        return
    _configure(dsn)


def _configure(dsn: str) -> None:
    from sentry_sdk.integrations.atexit import AtexitIntegration
    from sentry_sdk.integrations.celery import CeleryIntegration
    from sentry_sdk.integrations.dedupe import DedupeIntegration
    from sentry_sdk.integrations.django import DjangoIntegration
    from sentry_sdk.integrations.excepthook import ExcepthookIntegration
    from sentry_sdk.integrations.logging import LoggingIntegration

    try:
        sentry_sdk.init(
            dsn=dsn,
            environment="production",
            default_integrations=False,
            integrations=[
                DjangoIntegration(),
                CeleryIntegration(propagate_traces=False),
                LoggingIntegration(level=None, event_level=None),
                DedupeIntegration(),
                ExcepthookIntegration(),
                AtexitIntegration(),
            ],
            data_collection={
                "user_info": False,
                "http_bodies": [],
                "database_query_data": False,
                "stack_frame_variables": False,
                "frame_context_lines": 0,
            },
            ignore_errors=[Http404, NotFound, Throttled],
            before_send=_before_send,
            before_breadcrumb=_breadcrumb,
            auto_session_tracking=False,
            send_client_reports=False,
            trace_propagation_targets=[],
            shutdown_timeout=FLUSH_TIMEOUT,
        )
    except Exception:
        logging.getLogger(__name__).warning("Не удалось включить Sentry.")


@contextmanager
def request_scope(request):
    if not sentry_sdk.is_initialized():
        yield
        return

    def add_django_user(event, hint):
        # Django вне DRF. Не вычисляем ленивый request.user при ошибке.
        values = event.get("exception", {}).get("values", [])
        if values and values[-1].get("mechanism", {}).get("type") == "django":
            user = getattr(request, "_cached_user", None)
            if user is not None and user.is_authenticated:
                event["user"] = {"id": str(user.pk)}
        return event

    with sentry_sdk.new_scope() as scope:
        scope.add_event_processor(add_django_user)
        yield


def capture_error(exc: Exception, *, user_id: int | None = None) -> None:
    if sentry_sdk.is_initialized():
        # Идентификатор относится только к этому событию, не ко всему scope.
        with suppress(Exception):
            sentry_sdk.capture_exception(
                exc, user={"id": str(user_id)} if user_id else {}
            )
