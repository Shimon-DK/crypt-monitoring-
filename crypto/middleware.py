from collections.abc import Callable, Mapping

from django.http import HttpRequest, HttpResponse, JsonResponse
from rest_framework.response import Response

from .exceptions import HTTP_ERRORS, extract_error_detail, format_error
from .sentry import request_scope


class APIErrorResponseMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        with request_scope(request):
            response = self.get_response(request)
        if (
            not (request.path_info == "/api" or request.path_info.startswith("/api/"))
            or not 400 <= response.status_code <= 599
        ):
            return response

        message, code = HTTP_ERRORS.get(
            response.status_code,
            (f"Ошибка HTTP {response.status_code}.", "http_error"),
        )
        payload = {"error": message, "code": code}
        if isinstance(response, Response) and response.status_code != 500:
            detail = response.data
            if (
                isinstance(detail, Mapping)
                and isinstance(detail.get("error"), str)
                and isinstance(detail.get("code"), str)
            ):
                payload = {key: detail[key] for key in ("error", "code")}
            else:
                detail, raw_code = extract_error_detail(detail, code)
                if isinstance(raw_code, str):
                    code = raw_code
                payload = {
                    "error": (format_error(detail) if detail is not None else "")
                    or message,
                    "code": code,
                }
        if isinstance(response, Response):
            response.data = payload
        response.content = JsonResponse(payload).content
        response["Content-Type"] = "application/json"
        if "Content-Length" in response:
            response["Content-Length"] = str(len(response.content))
        return response
