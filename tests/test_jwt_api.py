import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import jwt
import pytest
from django.db import OperationalError
from django.urls import resolve, reverse
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from crypto.models import CoinPrice, Snapshot, WatchlistItem
from providers import CryptoDataSource

pytestmark = pytest.mark.django_db


@pytest.fixture
def api_client():
    return APIClient()


@pytest.fixture
def credentials():
    return {"username": "jwt_user", "password": "ПарольДляТеста42!"}


@pytest.fixture
def user(django_user_model, credentials):
    return django_user_model.objects.create_user(**credentials)


@pytest.fixture
def token_pair(api_client, user, credentials):
    response = api_client.post("/api/v1/token/", credentials, format="json")
    assert response.status_code == 200
    return response.json()


def test_token_routes_use_standard_views():
    assert reverse("token_obtain_pair", kwargs={"version": "v1"}) == "/api/v1/token/"
    assert (
        reverse("token_refresh", kwargs={"version": "v1"}) == "/api/v1/token/refresh/"
    )
    assert getattr(resolve("/api/v1/token/").func, "view_class") is TokenObtainPairView
    assert (
        getattr(resolve("/api/v1/token/refresh/").func, "view_class")
        is TokenRefreshView
    )


def test_valid_credentials_return_access_and_refresh(token_pair, user):
    assert set(token_pair) == {"access", "refresh"}
    access = AccessToken(token_pair["access"])
    refresh = RefreshToken(token_pair["refresh"])
    assert access["user_id"] == str(user.pk)
    assert refresh["user_id"] == str(user.pk)
    access_exp = access["exp"]
    access_iat = access["iat"]
    assert isinstance(access_exp, int)
    assert isinstance(access_iat, int)
    assert access_exp - access_iat == 300
    refresh_exp = refresh["exp"]
    refresh_iat = refresh["iat"]
    assert isinstance(refresh_exp, int)
    assert isinstance(refresh_iat, int)
    assert refresh_exp - refresh_iat == 86400


@pytest.mark.parametrize("debug", [False, True])
def test_refresh_returns_new_access_without_rotation(
    settings, debug, api_client, token_pair, user, caplog
):
    settings.DEBUG = debug
    original_access = AccessToken(token_pair["access"])
    for _ in range(2):
        response = api_client.post(
            "/api/v1/token/refresh/", {"refresh": token_pair["refresh"]}, format="json"
        )
        assert response.status_code == 200
        assert set(response.json()) == {"access"}
        access = AccessToken(response.json()["access"])
        assert access["user_id"] == str(user.pk)
        assert access["jti"] != original_access["jti"]
        access_exp = access["exp"]
        access_iat = access["iat"]
        assert isinstance(access_exp, int)
        assert isinstance(access_iat, int)
        assert access_exp - access_iat == 300
        api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.json()['access']}")
        authenticated = api_client.get("/api/v1/snapshots/")
        assert authenticated.status_code == 200
        assert authenticated.renderer_context["request"].user == user
        api_client.credentials()
    assert not any(record.levelno >= logging.ERROR for record in caplog.records)
    for token in token_pair.values():
        assert bool(token not in caplog.text)


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("account_state", ["deleted", "inactive"])
def test_refresh_rejects_unavailable_account_without_tokens_or_internal_details(
    settings, debug, api_client, token_pair, user, account_state, caplog
):
    settings.DEBUG = debug
    private_username = "private-refresh-account-marker"
    user.username = private_username
    user.save(update_fields=["username"])
    if account_state == "deleted":
        user.delete()
    else:
        user.is_active = False
        user.save(update_fields=["is_active"])
    response = api_client.post(
        "/api/v1/token/refresh/", {"refresh": token_pair["refresh"]}, format="json"
    )
    assert response.status_code == 401
    assert response.json() == {
        "error": "No active account found for the given token.",
        "code": "no_active_account",
    }
    assert response["WWW-Authenticate"] == 'Bearer realm="api"'
    assert not {"access", "refresh"}.intersection(response.json())
    assert not any(record.levelno >= logging.ERROR for record in caplog.records)
    assert all(record.exc_info is None for record in caplog.records)
    for value in [*token_pair.values(), private_username, settings.SECRET_KEY]:
        assert bool(value not in response.content.decode())
        assert bool(value not in caplog.text)
    for marker in ("DoesNotExist", "Traceback", "SELECT"):
        assert marker not in response.content.decode() and marker not in caplog.text


@pytest.mark.parametrize("debug", [False, True])
def test_refresh_does_not_misclassify_database_failure_as_invalid_account(
    settings, debug, api_client, token_pair, user, monkeypatch, caplog
):
    settings.DEBUG = debug

    def unavailable(*args, **kwargs):
        raise OperationalError(
            "private-refresh-database-marker " + token_pair["refresh"]
        )

    monkeypatch.setattr(type(user).objects, "get", unavailable)
    response = api_client.post(
        "/api/v1/token/refresh/", {"refresh": token_pair["refresh"]}, format="json"
    )
    assert response.status_code == 500
    assert response.json() == {
        "error": "Внутренняя ошибка сервера.",
        "code": "internal_server_error",
    }
    for value in [token_pair["refresh"], "private-refresh-database-marker"]:
        assert bool(value not in response.content.decode())
        assert bool(value not in caplog.text)


@pytest.mark.parametrize(
    "overrides",
    [{"password": "НеверныйПароль"}, {"username": "missing_user"}],
)
def test_invalid_credentials_do_not_return_tokens(
    api_client, user, credentials, overrides
):
    response = api_client.post("/api/v1/token/", credentials | overrides, format="json")

    assert response.status_code == 401
    assert not {"access", "refresh"}.intersection(response.json())


def test_inactive_user_cannot_obtain_tokens(api_client, user, credentials):
    user.is_active = False
    user.save(update_fields=["is_active"])

    response = api_client.post("/api/v1/token/", credentials, format="json")

    assert response.status_code == 401
    assert not {"access", "refresh"}.intersection(response.json())


@pytest.mark.parametrize("kind", ["malformed", "tampered", "expired", "access"])
@pytest.mark.parametrize("debug", [False, True])
def test_invalid_refresh_is_rejected(
    settings, debug, api_client, token_pair, kind, caplog
):
    settings.DEBUG = debug
    if kind == "malformed":
        token = "invalid.token"
    elif kind == "tampered":
        header, payload, signature = token_pair["refresh"].split(".")
        replacement = "A" if signature[0] != "A" else "B"
        token = f"{header}.{payload}.{replacement}{signature[1:]}"
    elif kind == "expired":
        refresh = RefreshToken(token_pair["refresh"])
        refresh.set_exp(
            from_time=refresh.current_time - timedelta(days=2),
            lifetime=timedelta(days=1),
        )
        token = str(refresh)
    else:
        token = token_pair["access"]

    response = api_client.post(
        "/api/v1/token/refresh/", {"refresh": token}, format="json"
    )

    assert response.status_code == 401
    assert set(response.json()) == {"error", "code"}
    assert response.json()["code"] == "token_not_valid"
    assert response["WWW-Authenticate"] == 'Bearer realm="api"'
    assert not {"access", "refresh"}.intersection(response.json())
    assert not any(record.levelno >= logging.ERROR for record in caplog.records)
    assert bool(token not in response.content.decode())
    assert bool(token not in caplog.text)


@pytest.mark.parametrize("data", [{}, {"refresh": ""}, {"refresh": None}])
def test_missing_or_empty_refresh_is_rejected(api_client, data):
    response = api_client.post("/api/v1/token/refresh/", data, format="json")

    assert response.status_code == 400
    assert "access" not in response.json()
    assert set(response.json()) == {"error", "code"}
    assert response.json()["code"] == "validation_error"
    assert "refresh:" in response.json()["error"]


@pytest.mark.parametrize("data", [{}, {"username": "jwt_user"}, {"password": "Пароль"}])
def test_missing_credentials_are_rejected(api_client, data):
    response = api_client.post("/api/v1/token/", data, format="json")

    assert response.status_code == 400
    assert not {"access", "refresh"}.intersection(response.json())


def test_access_authenticates_user(api_client, token_pair, user):
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {token_pair['access']}")

    response = api_client.get("/api/v1/snapshots/")

    assert response.status_code == 200
    assert response.renderer_context["request"].user == user


@pytest.mark.parametrize("token_kind", ["refresh", "malformed"])
def test_invalid_bearer_is_rejected(api_client, token_pair, token_kind):
    token = token_pair["refresh"] if token_kind == "refresh" else "invalid.token"
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    response = api_client.get("/api/v1/snapshots/")

    assert response.status_code == 401


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("forgery", ["changed_signature", "different_signing_key"])
@pytest.mark.parametrize(
    "route", ["watchlist_list", "watchlist_create", "watchlist_delete", "task_create"]
)
def test_forged_access_signature_is_rejected_without_side_effects(
    settings,
    debug,
    forgery,
    route,
    api_client,
    token_pair,
    user,
    django_user_model,
    monkeypatch,
    caplog,
):
    settings.DEBUG = debug
    # Valid active staff claims ensure permissions cannot mask a signature bypass.
    user.is_staff = True
    user.save(update_fields=["is_staff"])
    other_user = django_user_model.objects.create_user(username="other_jwt_user")
    own_item = WatchlistItem.objects.create(user=user, symbol="BTC")
    WatchlistItem.objects.create(user=other_user, symbol="ETH")
    snapshot = Snapshot.objects.create()
    CoinPrice.objects.create(
        snapshot=snapshot,
        name="Bitcoin",
        symbol="BTC",
        price=100.0,
        change_24h=0.0,
        total_volume=1000.0,
        market_cap=10000.0,
    )
    tables = (django_user_model, Snapshot, CoinPrice, WatchlistItem)
    before = [list(model.objects.order_by("pk").values()) for model in tables]

    original = token_pair["access"]
    access = AccessToken(original)
    if forgery == "changed_signature":
        header, payload, signature = original.split(".")
        replacement = "A" if signature[0] != "A" else "B"
        token = f"{header}.{payload}.{replacement}{signature[1:]}"
    else:
        token = jwt.encode(
            access.payload,
            "test-only-untrusted-access-signing-key-crypt11",
            algorithm="HS256",
        )
    assert bool(token != original)
    assert bool(token.split(".")[:2] == original.split(".")[:2])

    provider = Mock(spec=CryptoDataSource)
    provider.symbol_exists.return_value = True
    create_provider = Mock(return_value=provider)
    monkeypatch.setattr("crypto.views.create_exchange_provider", create_provider)
    submit = Mock(
        return_value=SimpleNamespace(id="00000000-0000-4000-8000-000000000001")
    )
    monkeypatch.setattr("crypto.views.collect_snapshot.apply_async", submit)
    synchronous = Mock()
    monkeypatch.setattr("crypto.views.collect_snapshot.apply", synchronous)
    monkeypatch.setattr("crypto.views.collect_snapshot.run", synchronous)
    paths = {
        "watchlist_list": ("get", "/api/v1/watchlist/"),
        "watchlist_create": ("post", "/api/v1/watchlist/"),
        "watchlist_delete": ("delete", f"/api/v1/watchlist/{own_item.pk}/"),
        "task_create": ("post", "/api/v1/tasks/snapshots/"),
    }
    method, path = paths[route]
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    response = getattr(api_client, method)(
        path, {"symbol": "SOL"} if route == "watchlist_create" else {}, format="json"
    )

    assert response.status_code == 401
    assert response.json() == {
        "error": "Токен недействителен или срок его действия истек."
        if route == "task_create"
        else "Given token not valid for any token type",
        "code": "token_not_valid",
    }
    assert response["Content-Type"].startswith("application/json")
    assert response["WWW-Authenticate"] == 'Bearer realm="api"'
    submit.assert_not_called()
    synchronous.assert_not_called()
    create_provider.assert_not_called()
    provider.symbol_exists.assert_not_called()
    after = [list(model.objects.order_by("pk").values()) for model in tables]
    assert bool(after == before)
    for value in (original, token, settings.SECRET_KEY):
        assert bool(value not in response.content.decode())
        assert bool(value not in caplog.text)


@pytest.mark.parametrize("route", ["snapshots", "snapshot_detail", "coins"])
def test_crypt6_endpoints_remain_public(api_client, route):
    snapshot = Snapshot.objects.create()
    paths = {
        "snapshots": "/api/v1/snapshots/",
        "snapshot_detail": f"/api/v1/snapshots/{snapshot.pk}/",
        "coins": "/api/v1/coins/",
    }

    response = api_client.get(paths[route])

    assert response.status_code == 200
    assert response.renderer_context["request"].user.is_anonymous


@pytest.mark.parametrize("path", ["/api/v1/token/", "/api/v1/token/refresh/"])
def test_token_endpoints_reject_get(api_client, path):
    assert api_client.get(path).status_code == 405
