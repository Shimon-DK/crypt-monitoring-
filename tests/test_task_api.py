from base64 import b64encode
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock
from uuid import UUID

import pytest
from celery import Celery
from celery.backends.redis import RedisBackend
from celery.result import AsyncResult
from django.http import QueryDict
from django.urls import resolve, reverse
from kombu.exceptions import OperationalError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from config import celery_app
from crypto.serializers import SnapshotTaskRequestSerializer

TASK_ID = "64d5874d-1dd6-4a7d-89ab-20200c398da6"
CREATE_URL = "/api/v1/tasks/snapshots/"
STATUS_URL = f"/api/v1/tasks/{TASK_ID}/"


@pytest.fixture
def api_client():
    client = APIClient()
    client.force_authenticate(
        # Изолируем permission-проверку от модели и БД минимальным объектом.
        user=SimpleNamespace(  # type: ignore[arg-type]
            pk=1,
            is_authenticated=True,
            is_active=True,
            is_staff=True,
            is_superuser=False,
        )
    )
    return client


@pytest.fixture(autouse=True)
def celery_boundary(monkeypatch):
    submit = Mock(return_value=SimpleNamespace(id=TASK_ID))
    monkeypatch.setattr("crypto.views.collect_snapshot.apply_async", submit)
    reject_sync = Mock(side_effect=AssertionError("Синхронный сбор запрещен"))
    monkeypatch.setattr("crypto.views.collect_snapshot.run", reject_sync)
    monkeypatch.setattr("crypto.views.collect_snapshot.apply", reject_sync)
    task = Mock(spec=AsyncResult)
    task.state = "PENDING"
    task.get.side_effect = AssertionError("Ожидание результата запрещено")
    type(task).traceback = PropertyMock(
        side_effect=AssertionError("Чтение traceback запрещено")
    )
    factory = Mock(return_value=task)
    monkeypatch.setattr("crypto.views.AsyncResult", factory)
    return SimpleNamespace(submit=submit, factory=factory, task=task)


def test_task_routes_use_project_api_prefix():
    assert reverse("snapshot-task-create", kwargs={"version": "v1"}) == CREATE_URL
    assert (
        reverse("task-status", kwargs={"version": "v1", "task_id": TASK_ID})
        == STATUS_URL
    )
    assert resolve(CREATE_URL).view_name == "snapshot-task-create"
    assert resolve(STATUS_URL).view_name == "task-status"


def test_anonymous_can_inspect_collection_options_without_starting_task(
    celery_boundary,
):
    response = APIClient().options(CREATE_URL)

    assert response.status_code == 200
    assert set(response["Allow"].split(", ")) == {"POST", "OPTIONS"}
    celery_boundary.submit.assert_not_called()
    celery_boundary.factory.assert_not_called()


@pytest.mark.parametrize(
    "payload, expected",
    [
        ({}, {"source": "cmc", "top": 3}),
        ({"source": "coingecko", "top": 1}, {"source": "coingecko", "top": 1}),
        ({"source": "cmc", "top": 100}, {"source": "cmc", "top": 100}),
        ({"top": "4"}, {"source": "cmc", "top": 4}),
    ],
)
def test_post_enqueues_without_running_or_waiting(
    api_url, api_client, celery_boundary, payload, expected
):
    response = api_client.post(api_url("snapshot-task-create"), payload, format="json")

    assert response.status_code == 202
    assert response.json() == {"task_id": TASK_ID}
    celery_boundary.submit.assert_called_once_with(kwargs=expected)
    celery_boundary.factory.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        {"source": "invalid"},
        {"source": "coinmarketcap"},
        {"source": "CMC"},
        {"source": " cmc "},
        {"source": ""},
        {"source": None},
        {"source": True},
        {"source": []},
        {"source": {}},
        {"top": 0},
        {"top": -1},
        {"top": 1.5},
        {"top": True},
        {"top": None},
        {"top": ""},
        {"top": "abc"},
        {"top": []},
        {"top": {}},
        {"top": "9" * 1001},
        {"soruce": "coingecko"},
        [],
        "cmc",
        None,
    ],
)
def test_invalid_post_is_rejected_before_queue(
    api_url, api_client, celery_boundary, payload
):
    response = (
        api_client.post(
            api_url("snapshot-task-create"), "null", content_type="application/json"
        )
        if payload is None
        else api_client.post(api_url("snapshot-task-create"), payload, format="json")
    )

    assert response.status_code == 400
    celery_boundary.submit.assert_not_called()
    celery_boundary.factory.assert_not_called()


def test_repeated_form_parameters_are_rejected(api_url, api_client, celery_boundary):
    response = api_client.post(
        api_url("snapshot-task-create"),
        "source=cmc&source=coingecko&top=1&top=3",
        content_type="application/x-www-form-urlencoded",
    )

    assert response.status_code == 400
    celery_boundary.submit.assert_not_called()


@pytest.mark.parametrize("value", [0, -1, "0"])
def test_top_minimum_keeps_error_contract(api_url, api_client, celery_boundary, value):
    response = api_client.post(
        api_url("snapshot-task-create"), {"top": value}, format="json"
    )

    assert response.status_code == 400
    assert response.json() == {
        "error": "top: limit должен быть не меньше 1",
        "code": "validation_error",
    }
    celery_boundary.submit.assert_not_called()


@pytest.mark.parametrize("parameter", ["source", "top"])
def test_querydict_repetitions_have_common_error(parameter):
    data = QueryDict(f"{parameter}=1&{parameter}=2")
    serializer = SnapshotTaskRequestSerializer(data=data)

    assert not serializer.is_valid()
    assert serializer.errors == {
        parameter: ["Параметр должен быть передан только один раз."]
    }


def test_mapping_getlist_attribute_is_not_treated_as_querydict():
    class MappingWithGetlist(dict[str, object]):
        def getlist(self, name):
            raise AssertionError("getlist допустим только для QueryDict")

    serializer = SnapshotTaskRequestSerializer(data=MappingWithGetlist(top=1))

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data == {"source": "cmc", "top": 1}


def test_form_unknown_parameters_remain_rejected(api_url, api_client, celery_boundary):
    response = api_client.post(
        api_url("snapshot-task-create"),
        "top=1&unknown=1&unknown=2",
        content_type="application/x-www-form-urlencoded",
    )

    assert response.status_code == 400
    assert response.json() == {
        "error": "unknown: Неизвестный параметр.",
        "code": "validation_error",
    }
    celery_boundary.submit.assert_not_called()


@pytest.mark.parametrize("state", ["PENDING", "STARTED", "RETRY", "FAILURE"])
def test_non_success_does_not_read_private_result(
    api_url, api_client, celery_boundary, state
):
    celery_boundary.task.state = state
    type(celery_boundary.task).result = PropertyMock(
        side_effect=AssertionError("Чтение внутренних данных запрещено")
    )

    response = api_client.get(api_url("task-status", task_id=TASK_ID))

    assert response.status_code == 200
    data = response.json()
    assert data["task_id"] == TASK_ID
    assert data["state"] == state
    assert data["result"] is None
    celery_boundary.factory.assert_called_once_with(TASK_ID, app=celery_app)
    celery_boundary.task.get.assert_not_called()
    if state == "PENDING":
        assert "ID неизвестен" in data["detail"]
        assert "exists" not in data
    if state == "FAILURE":
        assert data["code"] == "task_failed"
        assert data["detail"] == "Не удалось выполнить задачу."


@pytest.mark.parametrize(
    "result",
    [
        {"snapshot_id": 42, "coins_count": 4},
        {"status": "skipped", "reason": "collection_in_progress"},
    ],
)
def test_success_returns_json_result(api_url, api_client, celery_boundary, result):
    celery_boundary.task.state = "SUCCESS"
    celery_boundary.task.result = result

    response = api_client.get(api_url("task-status", task_id=TASK_ID))

    assert response.status_code == 200
    assert response.json() == {
        "task_id": TASK_ID,
        "state": "SUCCESS",
        "result": result,
    }
    celery_boundary.task.get.assert_not_called()


@pytest.mark.parametrize(
    "result", [object(), float("nan"), RuntimeError("Внутренняя ошибка")]
)
def test_non_json_success_is_hidden(api_url, api_client, celery_boundary, result):
    celery_boundary.task.state = "SUCCESS"
    celery_boundary.task.result = result

    response = api_client.get(api_url("task-status", task_id=TASK_ID))

    assert response.status_code == 502
    assert response.json() == {
        "code": "invalid_task_result",
        "error": "Результат задачи недоступен.",
    }


@pytest.mark.parametrize("task_id", ["invalid", "123", "x" * 100])
def test_invalid_task_id_does_not_access_backend(api_client, celery_boundary, task_id):
    response = api_client.get(f"/api/v1/tasks/{task_id}/")

    assert response.status_code == 400
    celery_boundary.factory.assert_not_called()


def test_task_id_cannot_select_another_path(api_client, celery_boundary):
    response = api_client.get("/api/v1/tasks/../../config/")

    assert response.status_code == 404
    celery_boundary.factory.assert_not_called()


def test_uuid_is_normalized_before_backend_lookup(api_url, api_client, celery_boundary):
    response = api_client.get(api_url("task-status", task_id=UUID(TASK_ID).hex.upper()))

    assert response.status_code == 200
    assert response.json()["task_id"] == TASK_ID
    celery_boundary.factory.assert_called_once_with(TASK_ID, app=celery_app)


@pytest.mark.parametrize("route", ["create", "status"])
@pytest.mark.parametrize(
    "error", [OperationalError("Секрет брокера"), RedisConnectionError("Секрет Redis")]
)
def test_infrastructure_errors_are_sanitized(
    api_url, api_client, celery_boundary, route, error
):
    if route == "create":
        celery_boundary.submit.side_effect = error
        response = api_client.post(api_url("snapshot-task-create"), {}, format="json")
    else:
        type(celery_boundary.task).state = PropertyMock(side_effect=error)
        response = api_client.get(api_url("task-status", task_id=TASK_ID))

    assert response.status_code == 503
    assert response.json() == {
        "code": "task_service_unavailable",
        "error": "Сервис фоновых задач временно недоступен.",
    }
    assert "Секрет" not in response.content.decode()


@pytest.mark.parametrize("route", ["create", "status"])
@pytest.mark.parametrize("authenticated", [False, True])
def test_only_staff_can_manage_tasks(celery_boundary, route, authenticated):
    client = APIClient()
    if authenticated:
        client.force_authenticate(
            # Проверяем permission без модели пользователя и обращения к БД.
            user=SimpleNamespace(  # type: ignore[arg-type]
                is_authenticated=True, is_staff=False
            )
        )
    response = (
        client.post(CREATE_URL, {}, format="json")
        if route == "create"
        else client.get(STATUS_URL)
    )

    assert response.status_code == (403 if authenticated else 401)
    celery_boundary.submit.assert_not_called()
    celery_boundary.factory.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("is_staff", [False, True])
@pytest.mark.parametrize("route", ["create", "status"])
def test_jwt_staff_permission_works(
    django_user_model, celery_boundary, is_staff, route
):
    user = django_user_model.objects.create_user(
        username="task_operator", is_staff=is_staff
    )
    token = RefreshToken.for_user(user).access_token
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    response = (
        client.post(CREATE_URL, {}, format="json")
        if route == "create"
        else client.get(STATUS_URL)
    )

    expected_status = (202 if route == "create" else 200) if is_staff else 403
    assert response.status_code == expected_status
    assert celery_boundary.submit.call_count == int(is_staff and route == "create")
    assert celery_boundary.factory.call_count == int(is_staff and route == "status")


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["session", "basic"])
@pytest.mark.parametrize("route", ["create", "status"])
def test_only_jwt_authenticates_task_management(
    django_user_model, celery_boundary, mode, route
):
    user = django_user_model.objects.create_user(
        username="task_operator", password="ПарольДляТеста42!", is_staff=True
    )
    client = APIClient()
    if mode == "session":
        client.force_login(user)
    else:
        encoded = b64encode("task_operator:ПарольДляТеста42!".encode()).decode()
        client.credentials(HTTP_AUTHORIZATION=f"Basic {encoded}")

    response = (
        client.post(CREATE_URL, {}, format="json")
        if route == "create"
        else client.get(STATUS_URL)
    )

    assert response.status_code == 401
    celery_boundary.submit.assert_not_called()
    celery_boundary.factory.assert_not_called()


def test_collection_task_tracks_started_state():
    from crypto.tasks import collect_snapshot

    assert collect_snapshot.track_started is True


@pytest.mark.parametrize(
    "url, method",
    [(CREATE_URL, "get"), (STATUS_URL, "post"), (STATUS_URL, "delete")],
)
def test_unsupported_methods_are_rejected(api_client, celery_boundary, url, method):
    response = getattr(api_client, method)(url)

    assert response.status_code == 405
    celery_boundary.submit.assert_not_called()
    celery_boundary.factory.assert_not_called()


@pytest.mark.parametrize(
    "error", [ValueError("Скрытые данные"), TypeError("Скрытые данные")]
)
def test_invalid_backend_metadata_is_sanitized(
    api_url, api_client, celery_boundary, error
):
    type(celery_boundary.task).state = PropertyMock(side_effect=error)

    response = api_client.get(api_url("task-status", task_id=TASK_ID))

    assert response.status_code == 503
    assert response.json() == {
        "code": "task_service_unavailable",
        "error": "Сервис фоновых задач временно недоступен.",
    }


@pytest.fixture
def isolated_redis_app(monkeypatch):
    def reject_network(*args, **kwargs):
        raise AssertionError("Сеть запрещена в регрессионной проверке")

    monkeypatch.setattr("socket.socket.connect", reject_network)
    monkeypatch.setattr("celery.backends.redis.task_join_will_block", lambda: False)
    monkeypatch.setattr("kombu.utils.functional.sleep", lambda seconds: None)
    app = Celery(
        "api-regression",
        broker="memory://",
        backend="redis://127.0.0.1:1/1",
        fixups=[],
        set_as_current=False,
    )
    app.conf.result_backend_transport_options = (
        celery_app.conf.result_backend_transport_options.copy()
    )
    try:
        yield app
    finally:
        backend = app.backend
        assert isinstance(backend, RedisBackend)
        # RedisBackend создает consumer динамически; celery-types его не описывает.
        getattr(backend, "result_consumer").stop()
        app.close()


@pytest.mark.parametrize("error_class", [RedisConnectionError, RedisTimeoutError])
def test_real_celery_reconnect_chain_returns_503(
    api_url, api_client, celery_boundary, isolated_redis_app, monkeypatch, error_class
):
    backend = isolated_redis_app.backend
    client = Mock()
    error = error_class("Скрытые данные подключения")
    client.pubsub.return_value.subscribe.side_effect = error
    client.mget.side_effect = error
    monkeypatch.setattr(backend, "client", client)

    def submit(**kwargs):
        backend.on_task_call(None, TASK_ID)

    celery_boundary.submit.side_effect = submit

    response = api_client.post(api_url("snapshot-task-create"), {}, format="json")

    assert response.status_code == 503
    assert response.json() == {
        "code": "task_service_unavailable",
        "error": "Сервис фоновых задач временно недоступен.",
    }
    assert client.mget.call_count == 2
    assert "Скрытые" not in response.content.decode()


@pytest.mark.parametrize("route", ["create", "status"])
@pytest.mark.parametrize("cause", [None, ValueError("Ошибка программы")])
def test_unrelated_runtime_error_returns_safe_500_not_service_unavailable(
    api_url, api_client, celery_boundary, route, cause
):
    def fail(*args, **kwargs):
        raise RuntimeError("Ошибка программы") from cause

    if route == "create":
        celery_boundary.submit.side_effect = fail
    else:
        type(celery_boundary.task).state = PropertyMock(side_effect=fail)

    response = (
        api_client.post(api_url("snapshot-task-create"), {}, format="json")
        if route == "create"
        else api_client.get(api_url("task-status", task_id=TASK_ID))
    )
    assert response.status_code == 500
    assert response.json() == {
        "error": "Внутренняя ошибка сервера.",
        "code": "internal_server_error",
    }


def test_real_backend_decoder_failure_returns_502(
    api_url, api_client, celery_boundary, isolated_redis_app, monkeypatch
):
    read = Mock(return_value=b'{"PRIVATE_BACKEND_DATA": invalid')
    monkeypatch.setattr(isolated_redis_app.backend, "get", read)
    celery_boundary.factory.side_effect = lambda task_id, app: AsyncResult(
        task_id, app=isolated_redis_app
    )

    response = api_client.get(api_url("task-status", task_id=TASK_ID))

    assert response.status_code == 502
    assert response.json() == {
        "code": "invalid_task_result",
        "error": "Результат задачи недоступен.",
    }
    read.assert_called_once()
    assert "PRIVATE_BACKEND_DATA" not in response.content.decode()


@pytest.mark.parametrize("route", ["create", "status"])
@pytest.mark.parametrize("header", [None, "Bearer invalid", "Bearer"])
def test_authentication_errors_are_localized(celery_boundary, route, header):
    client = APIClient()
    if header is not None:
        client.credentials(HTTP_AUTHORIZATION=header)

    response = (
        client.post(CREATE_URL, {}, format="json")
        if route == "create"
        else client.get(STATUS_URL)
    )

    assert response.status_code == 401
    assert response["WWW-Authenticate"] == 'Bearer realm="api"'
    data = response.json()
    if header is None:
        assert data == {
            "error": "Для доступа требуется авторизация по JWT.",
            "code": "not_authenticated",
        }
    elif header == "Bearer":
        assert data == {
            "error": "Не удалось выполнить авторизацию по JWT.",
            "code": "bad_authorization_header",
        }
    else:
        message = "Given token not valid for any token type"
        assert data == {
            "error": message,
            "code": "token_not_valid",
        }
    celery_boundary.submit.assert_not_called()
    celery_boundary.factory.assert_not_called()


def test_existing_api_authentication_messages_are_unchanged():
    from django.utils.translation import override

    with override("en"):
        response = APIClient().get("/api/v1/watchlist/")

    assert response.status_code == 401
    assert response.json() == {
        "error": "Authentication credentials were not provided.",
        "code": "not_authenticated",
    }


def test_invalid_token_has_same_response_across_protected_endpoints(celery_boundary):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION="Bearer invalid")

    responses = [
        client.get("/api/v1/watchlist/"),
        client.post(CREATE_URL, {}, format="json"),
        client.get(STATUS_URL),
    ]

    for response in responses:
        assert response.status_code == 401
        assert response.json() == {
            "error": "Given token not valid for any token type",
            "code": "token_not_valid",
        }
        assert response["WWW-Authenticate"] == 'Bearer realm="api"'
    celery_boundary.submit.assert_not_called()
    celery_boundary.factory.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("route", ["create", "status"])
@pytest.mark.parametrize("mode", ["expired", "refresh", "inactive", "nonstaff"])
def test_real_jwt_errors_keep_status_and_public_codes(
    django_user_model, celery_boundary, route, mode
):
    user = django_user_model.objects.create_user(
        username="localized_operator", is_staff=mode != "nonstaff"
    )
    token = (
        RefreshToken.for_user(user) if mode == "refresh" else AccessToken.for_user(user)
    )
    if mode == "expired":
        token.set_exp(lifetime=timedelta(hours=-1))
    if mode == "inactive":
        user.is_active = False
        user.save(update_fields=["is_active"])
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    response = (
        client.post(CREATE_URL, {}, format="json")
        if route == "create"
        else client.get(STATUS_URL)
    )

    assert response.status_code == (403 if mode == "nonstaff" else 401)
    if mode == "nonstaff":
        assert "WWW-Authenticate" not in response
    else:
        assert response["WWW-Authenticate"] == 'Bearer realm="api"'
    data = response.json()
    if mode == "nonstaff":
        assert data == {
            "error": "Управление задачами доступно только сотрудникам.",
            "code": "permission_denied",
        }
    elif mode == "inactive":
        assert data == {
            "error": "Не удалось выполнить авторизацию по JWT.",
            "code": "user_inactive",
        }
    else:
        message = "Given token not valid for any token type"
        assert data == {"error": message, "code": "token_not_valid"}
    celery_boundary.submit.assert_not_called()
    celery_boundary.factory.assert_not_called()
