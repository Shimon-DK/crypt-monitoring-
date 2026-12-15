"""Подготовка серверной ревизии для штатного Django page cache."""

from collections.abc import Callable
from functools import wraps

from django.conf import settings
from django.http import HttpResponseBase
from django.template.response import SimpleTemplateResponse
from django.utils.cache import patch_cache_control
from rest_framework.request import Request

from . import analytics_cache

REVISION_HEADER = "X-Crypt-Cache-Revision"
REVISION_META = "HTTP_X_CRYPT_CACHE_REVISION"
DETAIL_RENDERED = "crypto.snapshot_detail_executed"


def _require_revalidation(response: HttpResponseBase) -> None:
    patch_cache_control(response, private=True, no_cache=True)


def snapshot_revision(
    view: Callable[..., HttpResponseBase],
) -> Callable[..., HttpResponseBase]:
    @wraps(view)
    def wrapped(request: Request, *args: object, **kwargs: object) -> HttpResponseBase:
        # Всегда заменяем клиентское значение до чтения ключа cache_page.
        # Пустая ревизия запрещает запись кеша в retrieve.
        request.META[REVISION_META] = analytics_cache.get_revision() or ""
        response = view(request, *args, **kwargs)
        if (
            settings.PROMETHEUS_ENABLED
            and request.method in {"GET", "HEAD"}
            and response.status_code == 200
            and request.accepted_renderer.format == "json"
        ):
            from .metrics import cache_lookups

            # cache_page возвращает готовый ответ, минуя тело retrieve.
            result = "miss" if request.META.get(DETAIL_RENDERED) else "hit"
            cache_lookups.labels("snapshot-detail:v1", result).inc()
        # cache_page обрабатывает Response после render. Внешнюю политику
        # применяем следующим callback, после сохранения серверной копии.
        if isinstance(response, SimpleTemplateResponse):
            response.add_post_render_callback(_require_revalidation)
        return response

    return wrapped
