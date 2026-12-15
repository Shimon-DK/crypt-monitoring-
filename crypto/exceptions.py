from collections.abc import Mapping
from typing import Any

from django.core.exceptions import BadRequest, SuspiciousOperation
from django.http.multipartparser import MultiPartParserError
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response
from rest_framework.views import exception_handler, set_rollback
from structlog.contextvars import bound_contextvars

from .api_logging import log_unexpected_exception
from .sentry import capture_error

HTTP_ERRORS = {
    400: ("Некорректный запрос.", "bad_request"),
    401: ("Требуется авторизация.", "not_authenticated"),
    403: ("Доступ запрещен.", "permission_denied"),
    404: ("Запись не найдена.", "not_found"),
    405: ("Метод не разрешен.", "method_not_allowed"),
    406: ("Запрошенный формат ответа недоступен.", "not_acceptable"),
    415: ("Формат запроса не поддерживается.", "unsupported_media_type"),
    429: ("Лимит запросов исчерпан.", "throttled"),
    500: ("Внутренняя ошибка сервера.", "internal_server_error"),
}


def format_error(detail: object, path: str = "") -> str:
    if isinstance(detail, Mapping):
        return "; ".join(
            format_error(value, f"{path}.{field}" if path else str(field))
            for field, value in detail.items()
        )
    if isinstance(detail, (list, tuple)):
        return "; ".join(
            format_error(
                value,
                f"{path}[{index}]"
                if isinstance(value, (Mapping, list, tuple))
                else path,
            )
            for index, value in enumerate(detail)
        )
    return f"{path}: {detail}" if path else str(detail)


def extract_error_detail(detail: object, default_code: str) -> tuple[object, object]:
    if isinstance(detail, Mapping) and "detail" in detail:
        return detail["detail"], detail.get("code", default_code)
    return detail, default_code


def error_response(detail: object, code: str, status_code: int) -> Response:
    set_rollback()
    return Response({"error": format_error(detail), "code": code}, status=status_code)


def api_exception_handler(exc: Exception, context: dict[str, Any]) -> Response | None:
    response = exception_handler(exc, context)
    # Django сохраняет HTTP 400 и штатное security-логирование; middleware задает JSON.
    if response is None and isinstance(
        exc, (BadRequest, SuspiciousOperation, MultiPartParserError)
    ):
        return None
    if response is None or response.status_code == 500:
        response = error_response(*HTTP_ERRORS[500], status_code=500)
        # Уже аутентифицированный DRF-пользователь. Повторно не запускаем
        # аутентификацию при обработке ошибки и не сохраняем сам request.
        user = getattr(context.get("request"), "_user", None)
        with bound_contextvars(
            api_action=getattr(context.get("view"), "action", None),
            api_user_id=getattr(user, "pk", None),
        ):
            log_unexpected_exception(exc, response)
            capture_error(exc, user_id=getattr(user, "pk", None))
        return response

    detail = response.data
    if isinstance(exc, ValidationError):
        code = "validation_error"
    else:
        code = HTTP_ERRORS.get(response.status_code, ("", "error"))[1]
        if isinstance(exc, APIException):
            codes = exc.get_codes()
            code = codes if isinstance(codes, str) else exc.default_code
        detail, raw_code = extract_error_detail(detail, code)
        code = str(raw_code)
    # Изменяем тело существующего ответа, сохраняя заголовки DRF.
    response.data = {"error": format_error(detail), "code": code}
    return response
