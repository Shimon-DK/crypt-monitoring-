"""Подготовка серверной ревизии для штатного Django page cache."""

from collections.abc import Callable
from functools import wraps

from django.http import HttpRequest, HttpResponseBase
from django.template.response import SimpleTemplateResponse
from django.utils.cache import patch_cache_control

from . import analytics_cache

REVISION_HEADER = "X-Crypt-Cache-Revision"
REVISION_META = "HTTP_X_CRYPT_CACHE_REVISION"


def _require_revalidation(response: HttpResponseBase) -> None:
    patch_cache_control(response, private=True, no_cache=True)


def snapshot_revision(
    view: Callable[..., HttpResponseBase],
) -> Callable[..., HttpResponseBase]:
    @wraps(view)
    def wrapped(
        request: HttpRequest, *args: object, **kwargs: object
    ) -> HttpResponseBase:
        # Всегда заменяем клиентское значение до чтения ключа cache_page.
        # Пустая ревизия запрещает запись кеша в retrieve.
        request.META[REVISION_META] = analytics_cache.get_revision() or ""
        response = view(request, *args, **kwargs)
        # cache_page обрабатывает Response после render. Внешнюю политику
        # применяем следующим callback, после сохранения серверной копии.
        if isinstance(response, SimpleTemplateResponse):
            response.add_post_render_callback(_require_revalidation)
        else:
            _require_revalidation(response)
        return response

    return wrapped
