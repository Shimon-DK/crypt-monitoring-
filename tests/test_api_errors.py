import logging
from io import StringIO

import pytest
from django.conf import settings as django_settings
from django.core.exceptions import BadRequest, SuspiciousOperation
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.db import connection
from django.http import Http404, HttpResponse
from django.http.multipartparser import MultiPartParserError
from django.template.response import SimpleTemplateResponse
from django.urls import include, path
from drf_spectacular.utils import extend_schema
from rest_framework.exceptions import APIException, ParseError, ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.test import APIClient
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken

from crypto.models import Snapshot

INTERNAL_MARKER = "private-test-backend-details"


class UnprintableError(RuntimeError):
    def __str__(self):
        raise AssertionError("Exception messages must not be inspected")


class CustomSuspiciousOperation(SuspiciousOperation):
    pass


def raise_sensitive_error(request, failure):
    # Deliberately put arbitrary values in every unsafe traceback component.
    message = request.body.decode() + repr(request.META) + request.get_full_path()
    message += django_settings.SECRET_KEY + django_settings.COINMARKETCAP_API_KEY
    if failure == "api_error":
        raise APIException(message)
    if failure == "unprintable":
        raise UnprintableError(message)
    try:
        raise ValueError(message)
    except ValueError as cause:
        error_class = {
            "bad_request": BadRequest,
            "suspicious": SuspiciousOperation,
            "security_subclass": CustomSuspiciousOperation,
            "multipart": MultiPartParserError,
        }.get(failure, RuntimeError)
        error = error_class(message)
        error.add_note(message)
        if failure == "context":
            raise error
        raise error from cause


@extend_schema(exclude=True)
class SensitiveErrorProbe(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request, failure, **kwargs):
        raise_sensitive_error(request, failure)


def plain_sensitive_error(request):
    raise_sensitive_error(request, "cause")


def plain_sensitive_bad_request(request, failure):
    raise_sensitive_error(request, failure)


def plain_security_error(request):
    raise CustomSuspiciousOperation(INTERNAL_MARKER)


def plain_rollback(request):
    Snapshot.objects.create()
    raise RuntimeError(INTERNAL_MARKER)


def rendering_error(request):
    class BrokenResponse(SimpleTemplateResponse):
        def render(self):
            raise_sensitive_error(request, "cause")

    return BrokenResponse("unused-template")


class SensitiveMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        failures = {
            "/api/middleware-error/": "cause",
            "/api/middleware-bad-request/": "bad_request",
            "/api/middleware-security-error/": "security_subclass",
        }
        if request.path_info in failures:
            raise_sensitive_error(request, failures[request.path_info])
        return self.get_response(request)


@extend_schema(exclude=True)
class ErrorProbe(APIView):
    permission_classes = [AllowAny]

    def get(self, request, failure, **kwargs):
        if failure == "validation":
            raise ValidationError(
                {
                    "items": [{"symbol": ["Обязательное поле."]}],
                    "non_field_errors": ["Несовместимые параметры."],
                }
            )
        if failure == "parse":
            raise ParseError("Некорректный JSON.")
        if failure == "not_found":
            raise Http404("Запись не найдена.")
        if failure == "forbidden":
            raise DjangoPermissionDenied("Доступ запрещен.")
        if failure == "api_error":
            raise APIException(INTERNAL_MARKER)
        if failure in {"bad_request", "suspicious", "multipart"}:
            error = {
                "bad_request": BadRequest,
                "suspicious": SuspiciousOperation,
                "multipart": MultiPartParserError,
            }[failure]
            raise error(INTERNAL_MARKER)
        if failure == "rollback":
            Snapshot.objects.create()
        raise RuntimeError(INTERNAL_MARKER)


def plain_error(request):
    raise RuntimeError(INTERNAL_MARKER)


@extend_schema(exclude=True)
class DirectResponseProbe(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request, status, **kwargs):
        response = Response(request.data["payload"], status=status)
        response["Content-Length"] = str(len(JSONRenderer().render(response.data)))
        response["X-Probe"] = "preserved"
        if status == 401:
            response["WWW-Authenticate"] = 'Bearer realm="api"'
        if status == 429:
            response["Retry-After"] = "17"
        return response


def plain_response(request, status):
    response = HttpResponse(INTERNAL_MARKER, status=status)
    response["Content-Length"] = str(len(response.content))
    if status == 401:
        response["WWW-Authenticate"] = 'Bearer realm="api"'
    if status == 429:
        response["Retry-After"] = "17"
    return response


urlpatterns = [
    path(
        "api/v1/direct-response/<int:status>/",
        DirectResponseProbe.as_view(),
        {"version": "v1"},
    ),
    path(
        "api/v1/sensitive-error/<str:failure>/",
        SensitiveErrorProbe.as_view(),
        {"version": "v1"},
    ),
    path("api/plain-sensitive-error/", plain_sensitive_error),
    path("api/plain-bad-request/<str:failure>/", plain_sensitive_bad_request),
    path("plain-security-error/", plain_security_error),
    path("api/plain-rollback/", plain_rollback),
    path("api/rendering-error/", rendering_error),
    path("plain-error/", plain_error),
    path(
        "api/v1/error-probe/<str:failure>/",
        ErrorProbe.as_view(),
        {"version": "v1"},
    ),
    path("api/plain-error/", plain_error),
    path("api/plain-response/<int:status>/", plain_response),
    path("", include("config.urls")),
]


@pytest.fixture(autouse=True)
def error_urlconf(settings):
    settings.ROOT_URLCONF = __name__


def assert_error(response, status, code):
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"error", "code"}
    assert isinstance(body["error"], str) and body["error"]
    assert body["code"] == code
    return body["error"]


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize(
    "status,default_code,default_message",
    [
        (400, "bad_request", "Некорректный запрос."),
        (401, "not_authenticated", "Требуется авторизация."),
        (403, "permission_denied", "Доступ запрещен."),
        (404, "not_found", "Запись не найдена."),
        (429, "throttled", "Лимит запросов исчерпан."),
        (500, "internal_server_error", "Внутренняя ошибка сервера."),
    ],
)
@pytest.mark.parametrize(
    "payload,message,code",
    [
        (
            {"detail": "Публичная ошибка.", "internal": INTERNAL_MARKER},
            "Публичная ошибка.",
            None,
        ),
        (
            {"items": [{"symbol": ["Обязательное поле."]}]},
            "items[0].symbol: Обязательное поле.",
            None,
        ),
        (["Первая ошибка.", "Вторая ошибка."], "Первая ошибка.; Вторая ошибка.", None),
        (None, None, None),
        ({}, None, None),
        ([], None, None),
        (
            {
                "error": "Публичная ошибка.",
                "code": "public_error",
                "internal": INTERNAL_MARKER,
            },
            "Публичная ошибка.",
            "public_error",
        ),
        (
            {
                "detail": "Публичная ошибка.",
                "code": "public_error",
                "internal": INTERNAL_MARKER,
            },
            "Публичная ошибка.",
            "public_error",
        ),
        ({"detail": "Публичная ошибка.", "code": 123}, "Публичная ошибка.", None),
    ],
    ids=[
        "detail",
        "fields",
        "list",
        "none",
        "empty-dict",
        "empty-list",
        "envelope",
        "detail-code",
        "detail-non-string-code",
    ],
)
def test_direct_drf_errors_are_normalized_without_duplicate_logs(
    settings,
    debug,
    status,
    default_code,
    default_message,
    payload,
    message,
    code,
    sensitive_request,
    api_error_logs,
):
    settings.DEBUG = debug
    values, headers = sensitive_request
    caplog, output = api_error_logs
    response = APIClient().post(
        f"/api/v1/direct-response/{status}/?access_token=" + values["query"],
        {"payload": payload, **values},
        format="json",
        **headers,
    )
    expected_code = default_code if status == 500 else code or default_code
    expected_message = default_message if status == 500 else message or default_message
    assert assert_error(response, status, expected_code) == expected_message
    assert response["X-Probe"] == "preserved"
    assert int(response["Content-Length"]) == len(response.content)
    if status == 401:
        assert response["WWW-Authenticate"] == 'Bearer realm="api"'
    if status == 429:
        assert response["Retry-After"] == "17"
    records = [r for r in caplog.records if r.name == "crypto.api.errors"]
    assert len(records) == (1 if status == 500 else 0)
    assert "Traceback" not in output.getvalue()
    for secret in [INTERNAL_MARKER, *values.values()]:
        assert secret not in response.content.decode()
        assert secret not in output.getvalue()
        assert secret not in caplog.text


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("payload", [{"detail": "Success", "code": "ok"}, [1, 2], None])
def test_direct_drf_success_responses_are_unchanged(
    settings, debug, payload, api_error_logs
):
    settings.DEBUG = debug
    response = APIClient().post(
        "/api/v1/direct-response/200/", {"payload": payload}, format="json"
    )
    assert response.status_code == 200
    if payload is None:
        assert response.content == b""
    else:
        assert response.json() == payload
    assert response["X-Probe"] == "preserved"
    assert int(response["Content-Length"]) == len(response.content)
    caplog, output = api_error_logs
    assert not output.getvalue() and not caplog.records


@pytest.mark.parametrize(
    "failure,status,code,message",
    [
        ("parse", 400, "parse_error", "Некорректный JSON."),
        ("not_found", 404, "not_found", "Запись не найдена."),
        ("forbidden", 403, "permission_denied", "Доступ запрещен."),
    ],
)
def test_handled_exceptions_have_uniform_envelope(failure, status, code, message):
    response = APIClient().get(f"/api/v1/error-probe/{failure}/")
    assert assert_error(response, status, code) == message


def test_nested_validation_errors_keep_field_paths_and_all_messages():
    response = APIClient().get("/api/v1/error-probe/validation/")
    assert assert_error(response, 400, "validation_error") == (
        "items[0].symbol: Обязательное поле.; "
        "non_field_errors: Несовместимые параметры."
    )


def test_unauthenticated_request_keeps_bearer_challenge():
    response = APIClient().get("/api/v1/watchlist/")
    assert_error(response, 401, "not_authenticated")
    assert response["WWW-Authenticate"] == 'Bearer realm="api"'


@pytest.mark.django_db
def test_authenticated_permission_denied_keeps_403(django_user_model):
    user = django_user_model.objects.create_user(username="ordinary_reader")
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}"
    )
    response = client.post("/api/v1/tasks/snapshots/", {}, format="json")
    assert_error(response, 403, "permission_denied")
    assert "WWW-Authenticate" not in response


def test_invalid_jwt_preserves_public_code_without_token_metadata():
    response = APIClient().get(
        "/api/v1/watchlist/", HTTP_AUTHORIZATION="Bearer invalid.token"
    )
    assert_error(response, 401, "token_not_valid")
    assert response["WWW-Authenticate"] == 'Bearer realm="api"'


@pytest.mark.parametrize("url", ["/api/v1/", "/api/v1/docs/", "/api/v1/schema/"])
def test_throttled_request_keeps_retry_after(url):
    client = APIClient()
    for _ in range(5):
        assert client.get(url).status_code == 200
    response = client.get(url)
    assert_error(response, 429, "throttled")
    assert int(response["Retry-After"]) > 0


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("failure", ["unknown", "api_error"])
def test_500_hides_internal_details_even_in_debug_mode(settings, debug, failure):
    settings.DEBUG = debug
    client = APIClient()
    client.raise_request_exception = False
    response = client.get(f"/api/v1/error-probe/{failure}/")
    assert assert_error(response, 500, "internal_server_error") == (
        "Внутренняя ошибка сервера."
    )
    assert INTERNAL_MARKER not in response.content.decode()
    assert "Traceback" not in response.content.decode()


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("url", ["/api/v1/missing/", "/api/coins/", "/api/v2/coins/"])
def test_unresolved_api_urls_have_uniform_404(settings, debug, url):
    settings.DEBUG = debug
    assert_error(APIClient().get(url), 404, "not_found")


@pytest.mark.parametrize("debug", [False, True])
def test_django_500_outside_drf_is_also_safe_for_api(settings, debug):
    settings.DEBUG = debug
    client = APIClient()
    client.raise_request_exception = False
    response = client.get("/api/plain-error/")
    assert_error(response, 500, "internal_server_error")
    assert INTERNAL_MARKER not in response.content.decode()


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("failure", ["bad_request", "suspicious", "multipart"])
def test_django_bad_requests_keep_400_and_hide_internal_details(
    settings, debug, failure
):
    settings.DEBUG = debug
    client = APIClient()
    client.raise_request_exception = False
    response = client.get(f"/api/v1/error-probe/{failure}/")
    assert_error(response, 400, "bad_request")
    assert INTERNAL_MARKER not in response.content.decode()


def test_error_formatting_preserves_append_slash_redirect():
    response = APIClient().get("/api/v1/coins")
    assert response.status_code == 301
    assert response["Location"] == "/api/v1/coins/"


def test_error_formatting_does_not_change_non_api_pages():
    response = APIClient().get("/missing-page/")
    assert response.status_code == 404
    assert response["Content-Type"].startswith("text/html")


@pytest.mark.parametrize(
    "status,code",
    [
        (400, "bad_request"),
        (401, "not_authenticated"),
        (403, "permission_denied"),
        (404, "not_found"),
        (429, "throttled"),
        (500, "internal_server_error"),
    ],
)
def test_django_errors_keep_headers_and_correct_content_length(status, code):
    response = APIClient().get(f"/api/plain-response/{status}/")
    assert_error(response, status, code)
    assert int(response["Content-Length"]) == len(response.content)
    assert INTERNAL_MARKER not in response.content.decode()
    if status == 401:
        assert response["WWW-Authenticate"] == 'Bearer realm="api"'
    if status == 429:
        assert response["Retry-After"] == "17"


def test_redis_failure_outside_task_view_is_safe_500(monkeypatch):
    from django.core.cache import cache
    from redis.exceptions import ConnectionError as RedisConnectionError

    def fail(*args, **kwargs):
        raise RedisConnectionError(INTERNAL_MARKER)

    monkeypatch.setattr(cache, "get", fail)
    response = APIClient().get("/api/v1/")
    assert_error(response, 500, "internal_server_error")
    assert INTERNAL_MARKER not in response.content.decode()


@pytest.mark.django_db(transaction=True)
def test_unexpected_500_rolls_back_atomic_request(monkeypatch):
    monkeypatch.setitem(connection.settings_dict, "ATOMIC_REQUESTS", True)
    client = APIClient()
    client.raise_request_exception = False
    response = client.get("/api/v1/error-probe/rollback/")
    assert_error(response, 500, "internal_server_error")
    assert Snapshot.objects.count() == 0


@pytest.fixture
def api_error_logs(caplog, monkeypatch):
    logger = logging.getLogger("crypto.api.errors")
    assert logger.propagate is False
    handlers = [
        handler for handler in logger.handlers if handler.name == "api_error_console"
    ]
    assert len(handlers) == 1
    output = StringIO()
    monkeypatch.setattr(handlers[0], "stream", output)
    return caplog, output


@pytest.fixture
def sensitive_request(settings):
    values = {
        "password": "test-only-password-unique",
        "access_token": "test-only-jwt-unique",
        "api_key": "test-only-api-key-unique",
        "unknown_field": "test-only-arbitrary-body-value",
        "query": "test-only-query-value",
        "cookie": "test-only-cookie-value",
        "secret": "test-only-django-secret-unique",
    }
    settings.SECRET_KEY = values["secret"]
    settings.COINMARKETCAP_API_KEY = values["api_key"]
    headers = {
        "HTTP_AUTHORIZATION": "Bearer " + values["access_token"],
        "HTTP_X_API_KEY": values["api_key"],
        "HTTP_COOKIE": "private_cookie=" + values["cookie"],
    }
    return values, headers


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize(
    "path, source, error_type, level",
    [
        (
            "/api/v1/sensitive-error/bad_request/",
            "django.request",
            "BadRequest",
            logging.WARNING,
        ),
        (
            "/api/v1/sensitive-error/multipart/",
            "django.request",
            "MultiPartParserError",
            logging.WARNING,
        ),
        (
            "/api/v1/sensitive-error/suspicious/",
            "django.security.SuspiciousOperation",
            "SuspiciousOperation",
            logging.ERROR,
        ),
        (
            "/api/v1/sensitive-error/security_subclass/",
            "django.security.CustomSuspiciousOperation",
            "CustomSuspiciousOperation",
            logging.ERROR,
        ),
        (
            "/api/plain-bad-request/bad_request/",
            "django.request",
            "BadRequest",
            logging.WARNING,
        ),
        (
            "/api/plain-bad-request/multipart/",
            "django.request",
            "MultiPartParserError",
            logging.WARNING,
        ),
        (
            "/api/plain-bad-request/suspicious/",
            "django.security.SuspiciousOperation",
            "SuspiciousOperation",
            logging.ERROR,
        ),
        (
            "/api/plain-bad-request/security_subclass/",
            "django.security.CustomSuspiciousOperation",
            "CustomSuspiciousOperation",
            logging.ERROR,
        ),
        (
            "/api/middleware-bad-request/",
            "django.request",
            "BadRequest",
            logging.WARNING,
        ),
        (
            "/api/middleware-security-error/",
            "django.security.CustomSuspiciousOperation",
            "CustomSuspiciousOperation",
            logging.ERROR,
        ),
    ],
)
def test_django_api_400_logs_one_safe_event(
    settings, debug, path, source, error_type, level, sensitive_request, api_error_logs
):
    settings.DEBUG = debug
    if path.startswith("/api/middleware-"):
        middleware = list(settings.MIDDLEWARE)
        position = middleware.index("crypto.middleware.APIErrorResponseMiddleware")
        middleware.insert(position + 1, __name__ + ".SensitiveMiddleware")
        settings.MIDDLEWARE = middleware
    values, headers = sensitive_request
    caplog, output = api_error_logs
    response = APIClient().post(
        path + "?access_token=" + values["query"], values, format="json", **headers
    )
    assert_error(response, 400, "bad_request")
    # Pytest observes both the security router and its destination. They must
    # see the same sanitized LogRecord, not two independently logged events.
    records = {id(record): record for record in caplog.records}
    assert len(records) == 1
    record = next(iter(records.values()))
    assert record.name == source
    assert record.status_code == 400 and record.levelno == level
    assert record.request is None
    assert record.exc_info is None and record.exc_text is None
    assert record.stack_info is None
    text = output.getvalue()
    assert text.count("API HTTP 400 event") == 1
    assert source in text and error_type in text
    assert "test_api_errors.py" in text and "raise_sensitive_error" in text
    assert "ValueError" in text and "line " in text
    for secret in values.values():
        assert bool(secret not in text)
        assert bool(secret not in response.content.decode())
        assert bool(secret not in repr(record.__dict__))
    assert "Authorization" not in text and "HTTP_AUTHORIZATION" not in text
    assert "message = request.body" not in text
    assert "raise error from cause" not in text


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("path", ["/api", "/api/", "/api/v1/unknown/"])
def test_api_security_400_without_exception_has_safe_status_log(
    settings, debug, path, rf, sensitive_request, api_error_logs
):
    settings.DEBUG = debug
    values, headers = sensitive_request
    request = rf.post(path, values, **headers)
    caplog, output = api_error_logs
    logging.getLogger("django.security.CustomEvent").error(
        "private event: %s",
        repr(values),
        extra={"status_code": 400, "request": request, "sensitive_context": values},
    )
    records = {id(record): record for record in caplog.records}
    assert len(records) == 1
    record = next(iter(records.values()))
    assert record.name == "django.security.CustomEvent" and record.status_code == 400
    assert record.levelno == logging.ERROR and record.request is None
    assert record.exc_info is None and record.exc_text is None
    assert "sensitive_context" not in record.__dict__
    text = output.getvalue()
    assert "django.security.CustomEvent" in text
    assert text.count("API HTTP 400 event") == 1
    assert "Traceback" not in text
    for secret in values.values():
        assert bool(secret not in text)
        assert bool(secret not in repr(record.__dict__))


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize(
    "path,status,logger_name",
    [
        ("/api/plain-bad-request/bad_request/", 400, "django"),
        ("/api/plain-bad-request/suspicious/", 400, "django.security"),
        ("/api/plain-sensitive-error/", 500, "django"),
    ],
)
def test_downstream_handlers_never_receive_sensitive_records(
    settings, debug, path, status, logger_name, sensitive_request, api_error_logs
):
    settings.DEBUG = debug
    values, headers = sensitive_request
    received = []

    class Observer(logging.Handler):
        def emit(self, record):
            received.append(record.__dict__.copy())

    observer = Observer()
    downstream = logging.getLogger(logger_name)
    downstream.addHandler(observer)
    try:
        client = APIClient()
        client.raise_request_exception = False
        response = client.post(
            path + "?access_token=" + values["query"], values, format="json", **headers
        )
    finally:
        downstream.removeHandler(observer)
        observer.close()

    assert response.status_code == status
    if logger_name == "django.security":
        assert len(received) == 1
        assert received[0]["status_code"] == 400
        assert received[0]["levelno"] == logging.ERROR
        assert received[0]["request"] is None
        assert received[0]["exc_info"] is None
    else:
        assert not received
    for secret in values.values():
        assert secret not in repr(received)
        assert secret not in response.content.decode()


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("name", ["django.security", "django.security.ExtraProbe"])
@pytest.mark.parametrize("with_exception", [False, True])
@pytest.mark.parametrize("level", [logging.WARNING, logging.ERROR])
def test_security_500_does_not_leak_to_additional_handler(
    settings, debug, name, with_exception, level, rf, sensitive_request, api_error_logs
):
    settings.DEBUG = debug
    values, headers = sensitive_request
    request = rf.post("/api/v1/coins/?token=" + values["query"], values, **headers)
    received = []

    class Observer(logging.Handler):
        def emit(self, record):
            received.append((record, record.__dict__.copy()))

    observer = Observer()
    parent = logging.getLogger("django.security")
    parent.addHandler(observer)
    try:
        try:
            raise ValueError(values["secret"])
        except ValueError:
            logging.getLogger(name).log(
                level,
                "private message: %s",
                values["password"],
                exc_info=with_exception,
                extra={
                    "status_code": 500,
                    "request": request,
                    "private_extra": values["api_key"],
                },
            )
    finally:
        parent.removeHandler(observer)
        observer.close()

    _, output = api_error_logs
    assert len(received) == 1
    record, fields = received[0]
    assert record.levelno == level and fields["status_code"] == 500
    assert fields["request"] is None
    assert fields["exc_info"] is None and fields["exc_text"] is None
    assert fields["stack_info"] is None and "private_extra" not in fields
    assert "secret" not in record.getMessage()
    assert output.getvalue().count("API ") == 1
    for secret in values.values():
        assert secret not in repr(fields)
        assert secret not in output.getvalue()


@pytest.mark.parametrize("debug", [False, True])
def test_non_api_security_500_keeps_original_record(
    settings, debug, rf, sensitive_request, api_error_logs
):
    settings.DEBUG = debug
    values, headers = sensitive_request
    request = rf.post("/outside/", values, **headers)
    received = []

    class Observer(logging.Handler):
        def emit(self, record):
            received.append(record.__dict__.copy())

    observer = Observer()
    parent = logging.getLogger("django.security")
    parent.addHandler(observer)
    try:
        try:
            raise ValueError(values["secret"])
        except ValueError:
            logging.getLogger("django.security.ExtraProbe").error(
                values["password"],
                exc_info=True,
                extra={
                    "status_code": 500,
                    "request": request,
                    "private_extra": values["api_key"],
                },
            )
    finally:
        parent.removeHandler(observer)
        observer.close()

    assert len(received) == 1
    assert received[0]["msg"] == values["password"]
    assert received[0]["request"] is request and received[0]["exc_info"]
    assert received[0]["private_extra"] == values["api_key"]
    _, output = api_error_logs
    assert not output.getvalue()


@pytest.mark.parametrize("debug", [False, True])
def test_non_api_security_exception_keeps_django_logging(
    settings, debug, api_error_logs
):
    settings.DEBUG = debug
    caplog, output = api_error_logs
    response = APIClient().get("/plain-security-error/")
    assert response.status_code == 400
    assert response["Content-Type"].startswith("text/html")
    assert not output.getvalue()
    records = {id(record): record for record in caplog.records}
    assert len(records) == 1
    record = next(iter(records.values()))
    assert record.name == "django.security.CustomSuspiciousOperation"
    assert record.levelno == logging.ERROR and record.status_code == 400
    assert record.request is not None and record.exc_info
    assert INTERNAL_MARKER in record.getMessage()


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize(
    "path, error_type",
    [
        ("/api/v1/sensitive-error/cause/", "RuntimeError"),
        ("/api/v1/sensitive-error/context/", "RuntimeError"),
        ("/api/v1/sensitive-error/api_error/", "APIException"),
        ("/api/v1/sensitive-error/unprintable/", "UnprintableError"),
        ("/api/plain-sensitive-error/", "RuntimeError"),
        ("/api/rendering-error/", "RuntimeError"),
        ("/api/middleware-error/", "RuntimeError"),
    ],
)
def test_unexpected_errors_log_one_safe_traceback(
    settings, debug, path, error_type, sensitive_request, api_error_logs
):
    settings.DEBUG = debug
    if path == "/api/middleware-error/":
        middleware = list(settings.MIDDLEWARE)
        position = middleware.index("crypto.middleware.APIErrorResponseMiddleware")
        middleware.insert(position + 1, __name__ + ".SensitiveMiddleware")
        settings.MIDDLEWARE = middleware
    values, headers = sensitive_request
    caplog, output = api_error_logs
    client = APIClient()
    client.raise_request_exception = False
    response = client.post(
        path + "?access_token=" + values["query"], values, format="json", **headers
    )

    assert_error(response, 500, "internal_server_error")
    records = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert len(records) == 1
    record = records[0]
    assert record.name == "crypto.api.errors"
    assert record.exc_info is None and record.exc_text is None
    assert record.stack_info is None and record.request is None
    assert record.status_code == 500
    text = output.getvalue()
    assert text.count("Unexpected API exception (values omitted).") == 1
    assert "Traceback (most recent call last):" in text
    assert "test_api_errors.py" in text and "raise_sensitive_error" in text
    assert "line " in text and error_type in text
    if error_type == "RuntimeError":
        assert "ValueError" in text
    for secret in values.values():
        assert bool(secret not in text)
        assert bool(secret not in response.content.decode())
        assert bool(secret not in repr(record.__dict__))
    assert "Authorization" not in text and "HTTP_AUTHORIZATION" not in text


@pytest.mark.parametrize("failure", ["parse", "validation", "not_found", "forbidden"])
def test_expected_errors_do_not_log_unexpected_tracebacks(failure, api_error_logs):
    caplog, output = api_error_logs
    response = APIClient().get(f"/api/v1/error-probe/{failure}/")
    assert response.status_code in {400, 403, 404}
    assert not output.getvalue()
    assert not any(record.name == "crypto.api.errors" for record in caplog.records)


def test_manual_500_logs_one_safe_status_record(api_error_logs):
    caplog, output = api_error_logs
    response = APIClient().get("/api/plain-response/500/")
    assert_error(response, 500, "internal_server_error")
    assert len(caplog.records) == 1
    assert caplog.records[0].name == "crypto.api.errors"
    assert caplog.records[0].request is None
    assert INTERNAL_MARKER not in output.getvalue()


def test_non_api_exception_keeps_django_logging(api_error_logs):
    caplog, output = api_error_logs
    client = APIClient()
    client.raise_request_exception = False
    assert client.get("/plain-error/").status_code == 500
    assert not output.getvalue()
    records = [record for record in caplog.records if record.name == "django.request"]
    assert len(records) == 1 and records[0].exc_info


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "path", ["/api/v1/error-probe/rollback/", "/api/plain-rollback/"]
)
def test_logged_500_preserves_atomic_request_rollback(
    monkeypatch, path, api_error_logs
):
    monkeypatch.setitem(connection.settings_dict, "ATOMIC_REQUESTS", True)
    client = APIClient()
    client.raise_request_exception = False
    response = client.get(path)
    assert_error(response, 500, "internal_server_error")
    assert Snapshot.objects.count() == 0
    caplog, output = api_error_logs
    assert output.getvalue()
    assert len([r for r in caplog.records if r.name == "crypto.api.errors"]) == 1
