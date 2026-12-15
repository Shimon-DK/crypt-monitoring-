import base64
import json
import logging
from io import StringIO
from unittest.mock import Mock

import pytest
import sentry_sdk
from django.core.management import call_command
from django.http import Http404
from django.urls import path
from rest_framework.exceptions import NotFound, Throttled
from rest_framework.test import APIClient
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import AccessToken

from crypto import sentry, tasks
from crypto.events import EventFormatter, log_event

MARKER = "private-marker"


class Probe(APIView):
    throttle_classes = []

    def post(self, request, kind):
        if kind == "missing":
            raise NotFound()
        if kind == "limit":
            raise Throttled(wait=7)
        log_event(logging.INFO, "validate_symbol")
        sentry_sdk.add_breadcrumb(message=MARKER, data={"sql": MARKER})
        sentry_sdk.set_context("provider", {"key": MARKER})
        sentry_sdk.set_extra("connection", MARKER)
        raise RuntimeError(request.data["body"]) from ValueError(MARKER)


def plain(request, kind):
    if kind == "missing":
        raise Http404()
    if kind == "session":
        assert request.user.is_authenticated
    raise RuntimeError(MARKER)


urlpatterns = [
    path("api/drf/<str:kind>/", Probe.as_view()),
    path("api/plain/<str:kind>/", plain),
]


def test_gate(monkeypatch, settings):
    assert not sentry_sdk.is_initialized()
    init = Mock()
    monkeypatch.setattr(sentry_sdk, "init", init)
    monkeypatch.setenv("SENTRY_DSN", MARKER)
    settings.DJANGO_ENVIRONMENT = "production"
    monkeypatch.delenv("CI", raising=False)
    sentry.initialize()  # pytest
    settings.TESTING = False
    monkeypatch.setenv("CI", "true")
    sentry.initialize()
    monkeypatch.delenv("CI")
    settings.DJANGO_ENVIRONMENT = "development"
    settings.DEBUG = False
    sentry.initialize()
    settings.DJANGO_ENVIRONMENT = "production"
    monkeypatch.setenv("SENTRY_DSN", " ")
    sentry.initialize()
    init.assert_not_called()
    with pytest.raises(RuntimeError, match=sentry.TEST_MESSAGE):
        call_command("raise_test_error")
    assert not sentry_sdk.is_initialized()


class Recorder(sentry_sdk.Transport):
    def __init__(self):
        super().__init__()
        self.events = []

    def capture_envelope(self, envelope):
        for item in envelope.items:
            assert item.type == "event"
            self.events.append(item.get_event())


@pytest.fixture
def recorder(monkeypatch, settings):
    settings.ROOT_URLCONF = __name__
    settings.DJANGO_ENVIRONMENT = "production"
    settings.TESTING = False
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")
    transport = Recorder()
    init = sentry_sdk.init
    monkeypatch.setattr(
        sentry_sdk, "init", lambda **kw: init(transport=transport, **kw)
    )
    previous = sentry_sdk.get_client()
    with sentry_sdk.isolation_scope():
        sentry.initialize()
        try:
            assert sentry_sdk.get_client().transport is transport
            yield transport
        finally:
            sentry_sdk.get_client().close()
            sentry_sdk.Scope.get_global_scope().set_client(previous)


def check_event(recorder, function, user=None):
    (event,) = recorder.events
    recorder.events.clear()
    assert event.get("user") == ({"id": str(user.pk)} if user else None)
    assert not {"request", "extra", "contexts", "fingerprint"} & event.keys()
    assert MARKER not in json.dumps(event)
    error = event["exception"]["values"][-1]
    assert error["type"] == "RuntimeError"
    frames = error["stacktrace"]["frames"]
    assert function in [f["function"] for f in frames]
    assert all("vars" not in f and "context_line" not in f for f in frames)
    return event


def test_command(recorder, monkeypatch):
    flush = Mock(wraps=sentry_sdk.flush)
    monkeypatch.setattr(sentry_sdk, "flush", flush)
    with pytest.raises(RuntimeError, match=sentry.TEST_MESSAGE) as error:
        call_command("raise_test_error")
    flush.assert_called_once_with(timeout=2)
    sentry_sdk.capture_exception(error.value)
    check_event(recorder, "handle")


def test_django_and_filtered_errors(recorder):
    client = APIClient(raise_request_exception=False)
    assert client.get("/api/plain/missing/").status_code == 404
    assert client.post("/api/drf/missing/").status_code == 404
    limited = client.post("/api/drf/limit/")
    assert limited.status_code == 429 and limited["Retry-After"] == "7"
    for exc in (NotFound(), Http404(), Throttled()):
        sentry_sdk.capture_exception(exc)
    logging.getLogger("django.request").error(MARKER)
    assert not recorder.events
    assert client.get("/api/plain/error/").status_code == 500
    check_event(recorder, "plain")


@pytest.mark.django_db
def test_users_and_task(recorder, django_user_model, monkeypatch, snapshot_lease):
    first, second = [
        django_user_model.objects.create_user(name, password=MARKER)
        for name in (MARKER, MARKER + "2")
    ]
    jwt = str(AccessToken.for_user(first))
    session = APIClient(raise_request_exception=False)
    session.force_login(first)
    assert session.get("/api/plain/session/").status_code == 500
    check_event(recorder, "plain", first)
    basic = base64.b64encode(f"{second.username}:{MARKER}".encode()).decode()
    for user, auth in (
        (first, f"Bearer {jwt}"),
        (second, f"Basic {basic}"),
        (first, None),
        (None, None),
    ):
        client = APIClient()
        if auth:
            client.credentials(HTTP_AUTHORIZATION=auth)
        elif user:
            client.force_login(user)
        client.cookies["probe"] = MARKER
        response = client.post(
            f"/api/drf/error/?key={MARKER}", {"body": MARKER}, format="json"
        )
        assert response.status_code == 500
        assert response.json()["code"] == "internal_server_error"
        event = check_event(recorder, "post", user)
        assert jwt not in json.dumps(event) and basic not in json.dumps(event)
        assert "validate_symbol" in json.dumps(event["breadcrumbs"])
    monkeypatch.setattr(
        tasks, "collect_market_snapshot", Mock(side_effect=RuntimeError(MARKER))
    )
    assert tasks.collect_snapshot.apply(throw=False).failed()
    event = check_event(recorder, "_collect_snapshot")
    assert "snapshot_failed" in json.dumps(event["breadcrumbs"])


def test_failed_transport(recorder, monkeypatch, snapshot_lease):
    output = StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(EventFormatter())
    logger = logging.getLogger("crypto.api.errors")
    monkeypatch.setattr(logger, "handlers", [*logger.handlers, handler])
    monkeypatch.setattr(recorder, "capture_envelope", Mock(side_effect=OSError))
    response = APIClient().post("/api/drf/error/", {"body": MARKER})
    assert response.status_code == 500
    assert response.json()["code"] == "internal_server_error"
    recorder.capture_envelope.assert_called_once()
    assert json.loads(output.getvalue())["event"] == "api_error"
    monkeypatch.setattr(
        tasks, "collect_market_snapshot", Mock(side_effect=RuntimeError(MARKER))
    )
    result = tasks.collect_snapshot.apply(throw=False)
    assert result.failed() and isinstance(result.result, RuntimeError)
    assert recorder.capture_envelope.call_count == 2
