from datetime import timedelta

import pytest
from django.urls import resolve, reverse
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from crypto.models import Snapshot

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
    response = api_client.post("/api/token/", credentials, format="json")
    assert response.status_code == 200
    return response.json()


def test_token_routes_use_standard_views():
    assert reverse("token_obtain_pair") == "/api/token/"
    assert reverse("token_refresh") == "/api/token/refresh/"
    assert getattr(resolve("/api/token/").func, "view_class") is TokenObtainPairView
    assert (
        getattr(resolve("/api/token/refresh/").func, "view_class") is TokenRefreshView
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


def test_refresh_returns_new_access_without_rotation(api_client, token_pair, user):
    original_access = AccessToken(token_pair["access"])
    for _ in range(2):
        response = api_client.post(
            "/api/token/refresh/", {"refresh": token_pair["refresh"]}, format="json"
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
        authenticated = api_client.get("/api/snapshots/")
        assert authenticated.status_code == 200
        assert authenticated.renderer_context["request"].user == user
        api_client.credentials()


@pytest.mark.parametrize(
    "overrides",
    [{"password": "НеверныйПароль"}, {"username": "missing_user"}],
)
def test_invalid_credentials_do_not_return_tokens(
    api_client, user, credentials, overrides
):
    response = api_client.post("/api/token/", credentials | overrides, format="json")

    assert response.status_code == 401
    assert not {"access", "refresh"}.intersection(response.json())


def test_inactive_user_cannot_obtain_tokens(api_client, user, credentials):
    user.is_active = False
    user.save(update_fields=["is_active"])

    response = api_client.post("/api/token/", credentials, format="json")

    assert response.status_code == 401
    assert not {"access", "refresh"}.intersection(response.json())


@pytest.mark.parametrize("kind", ["malformed", "tampered", "expired", "access"])
def test_invalid_refresh_is_rejected(api_client, token_pair, kind):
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

    response = api_client.post("/api/token/refresh/", {"refresh": token}, format="json")

    assert response.status_code == 401
    assert not {"access", "refresh"}.intersection(response.json())


@pytest.mark.parametrize("data", [{}, {"refresh": ""}, {"refresh": None}])
def test_missing_or_empty_refresh_is_rejected(api_client, data):
    response = api_client.post("/api/token/refresh/", data, format="json")

    assert response.status_code == 400
    assert "access" not in response.json()
    assert isinstance(response.json()["refresh"], list)


@pytest.mark.parametrize("data", [{}, {"username": "jwt_user"}, {"password": "Пароль"}])
def test_missing_credentials_are_rejected(api_client, data):
    response = api_client.post("/api/token/", data, format="json")

    assert response.status_code == 400
    assert not {"access", "refresh"}.intersection(response.json())


def test_access_authenticates_user(api_client, token_pair, user):
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {token_pair['access']}")

    response = api_client.get("/api/snapshots/")

    assert response.status_code == 200
    assert response.renderer_context["request"].user == user


@pytest.mark.parametrize("token_kind", ["refresh", "malformed"])
def test_invalid_bearer_is_rejected(api_client, token_pair, token_kind):
    token = token_pair["refresh"] if token_kind == "refresh" else "invalid.token"
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    response = api_client.get("/api/snapshots/")

    assert response.status_code == 401


@pytest.mark.parametrize("route", ["snapshots", "snapshot_detail", "coins"])
def test_crypt6_endpoints_remain_public(api_client, route):
    snapshot = Snapshot.objects.create()
    paths = {
        "snapshots": "/api/snapshots/",
        "snapshot_detail": f"/api/snapshots/{snapshot.pk}/",
        "coins": "/api/coins/",
    }

    response = api_client.get(paths[route])

    assert response.status_code == 200
    assert response.renderer_context["request"].user.is_anonymous


@pytest.mark.parametrize("path", ["/api/token/", "/api/token/refresh/"])
def test_token_endpoints_reject_get(api_client, path):
    assert api_client.get(path).status_code == 405
