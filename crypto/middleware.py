from collections.abc import Callable, Mapping

from django.http import HttpRequest, HttpResponse, JsonResponse
from rest_framework.response import Response

from .exceptions import HTTP_ERRORS, format_error


class APIErrorResponseMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        if (
            request.path_info == "/api" or request.path_info.startswith("/api/")
        ) and 400 <= response.status_code <= 599:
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
                    if isinstance(detail, Mapping) and "detail" in detail:
                        if isinstance(detail.get("code"), str):
                            code = detail["code"]
                        detail = detail["detail"]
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
