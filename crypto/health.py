"""Независимые проверки зависимостей без обращения к бизнес-данным."""

from contextlib import closing
from uuid import uuid4

import psycopg2
from django.core.cache import cache
from django.db import connection, transaction
from django.http import HttpRequest, JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from config import celery_app


def check_postgresql() -> None:
    params = {**connection.get_connection_params(), "connect_timeout": 2}
    with closing(psycopg2.connect(**params)) as database:
        with database.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = 2000")
            cursor.execute("SELECT 1")
            if cursor.fetchone() != (1,):
                raise RuntimeError


def check_redis() -> None:
    key = f"health:{uuid4().hex}"
    value = uuid4().hex
    cache.set(key, value, timeout=10)
    if cache.get(key) != value:
        raise RuntimeError


def check_broker() -> None:
    # Redis-транспорт Kombu выполняет PING при открытии канала.
    with celery_app.connection_for_write(
        connect_timeout=2,
        transport_options={"socket_connect_timeout": 2, "socket_timeout": 2},
    ) as broker:
        broker.ensure_connection(max_retries=0, timeout=2)


@transaction.non_atomic_requests
@require_GET
@never_cache
def health(request: HttpRequest) -> JsonResponse:
    checks = {}
    for name, probe in (
        ("postgresql", check_postgresql),
        ("redis", check_redis),
        ("celery_broker", check_broker),
    ):
        try:
            probe()
        except Exception:
            checks[name] = "error"
        else:
            checks[name] = "ok"

    ok = "error" not in checks.values()
    return JsonResponse(
        {"status": "ok" if ok else "degraded", "checks": checks},
        status=200 if ok else 503,
    )
