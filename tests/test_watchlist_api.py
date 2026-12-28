from base64 import b64encode
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from crypto import services
from crypto.models import Snapshot, WatchlistItem
from providers import CryptoDataSource, ProviderUnavailableError

pytestmark = pytest.mark.django_db


@pytest.fixture
def user(django_user_model, request):
    return django_user_model.objects.create_user(
        username="user_a", is_staff=getattr(request, "param", False)
    )


@pytest.fixture
def other_user(django_user_model):
    return django_user_model.objects.create_user(username="user_b")


@pytest.fixture
def api_client():
    return APIClient()


@pytest.fixture
def authenticated_client(api_client, user):
    token = RefreshToken.for_user(user).access_token
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return api_client


@pytest.fixture(autouse=True)
def provider(monkeypatch, settings):
    settings.EXCHANGE_PROVIDER = "coingecko"
    settings.COINGECKO_API_KEY = None
    mocked_provider = Mock(spec=CryptoDataSource)
    mocked_provider.symbol_exists.return_value = True
    monkeypatch.setattr(
        "provider_factory.create_provider", Mock(return_value=mocked_provider)
    )
    return mocked_provider


@pytest.mark.parametrize("method", ["get", "post", "delete"])
def test_watchlist_requires_credentials(api_client, user, provider, method):
    item = WatchlistItem.objects.create(user=user, symbol="BTC")
    path = (
        f"/api/v1/watchlist/{item.pk}/" if method == "delete" else "/api/v1/watchlist/"
    )

    response = getattr(api_client, method)(path, {"symbol": "ETH"}, format="json")

    assert response.status_code == 401
    assert response["WWW-Authenticate"].startswith("Bearer")
    assert WatchlistItem.objects.filter(pk=item.pk).exists()
    assert WatchlistItem.objects.count() == 1
    provider.symbol_exists.assert_not_called()


@pytest.mark.parametrize("mode", ["session", "basic"])
@pytest.mark.parametrize("method", ["get", "post", "delete"])
def test_session_and_basic_do_not_authenticate_watchlist(
    api_client, user, mode, method
):
    if mode == "session":
        api_client.force_login(user)
    else:
        password = "ПарольДляПроверки42!"
        user.set_password(password)
        user.save(update_fields=["password"])
        encoded = b64encode(f"{user.username}:{password}".encode()).decode()
        api_client.credentials(HTTP_AUTHORIZATION=f"Basic {encoded}")
    public_response = api_client.get("/api/v1/snapshots/")
    assert public_response.status_code == 200
    assert public_response.renderer_context["request"].user == user
    item = WatchlistItem.objects.create(user=user, symbol="BTC")
    path = (
        f"/api/v1/watchlist/{item.pk}/" if method == "delete" else "/api/v1/watchlist/"
    )

    response = getattr(api_client, method)(path, {"symbol": "ETH"}, format="json")

    assert response.status_code == 401
    assert WatchlistItem.objects.filter(pk=item.pk).exists()
    assert WatchlistItem.objects.count() == 1


def test_bearer_post_normalizes_symbol_and_uses_service(
    api_url, authenticated_client, user, provider, monkeypatch
):
    add_item = Mock(wraps=services.add_watchlist_item)
    monkeypatch.setattr(services, "add_watchlist_item", add_item)

    response = authenticated_client.post(
        api_url("watchlist-list"), {"symbol": " btc "}, format="json"
    )

    assert response.status_code == 201
    item = WatchlistItem.objects.get()
    assert response.json() == {"id": item.pk, "symbol": "BTC"}
    assert item.user == user
    assert item.symbol == "BTC"
    add_item.assert_called_once_with(user=user, symbol=" btc ", provider=provider)
    provider.symbol_exists.assert_called_once_with("BTC")


@pytest.mark.parametrize("user", [False, True], indirect=True, ids=["user", "staff"])
def test_body_and_query_cannot_replace_owner(authenticated_client, user, other_user):
    response = authenticated_client.post(
        f"/api/v1/watchlist/?user={other_user.pk}&user_id={other_user.pk}",
        {
            "symbol": "ETH",
            "user": other_user.pk,
            "user_id": other_user.pk,
            "id": 999999,
        },
        format="json",
    )

    assert response.status_code == 201
    item = WatchlistItem.objects.get()
    assert item.user == user
    assert response.json() == {"id": item.pk, "symbol": "ETH"}
    assert not WatchlistItem.objects.filter(user=other_user).exists()


def test_duplicate_returns_409_without_another_provider_call(
    api_url, authenticated_client, provider
):
    first = authenticated_client.post(
        api_url("watchlist-list"), {"symbol": "BTC"}, format="json"
    )
    assert first.status_code == 201

    response = authenticated_client.post(
        api_url("watchlist-list"), {"symbol": " bTc "}, format="json"
    )

    assert response.status_code == 409
    assert response.json() == {
        "code": "duplicate_watchlist_item",
        "error": "Монета уже есть в списке отслеживания",
    }
    assert WatchlistItem.objects.count() == 1
    provider.symbol_exists.assert_called_once_with("BTC")


def test_unknown_symbol_returns_400(api_url, authenticated_client, provider):
    provider.symbol_exists.return_value = False

    response = authenticated_client.post(
        api_url("watchlist-list"), {"symbol": "unknown"}, format="json"
    )

    assert response.status_code == 400
    assert response.json() == {
        "code": "unknown_symbol",
        "error": "Монета не найдена у провайдера",
    }
    assert WatchlistItem.objects.count() == 0
    provider.symbol_exists.assert_called_once_with("UNKNOWN")


@pytest.mark.parametrize(
    "symbol", [None, 1, 1.5, True, [], {}, "", "   ", "x" * 21, "ß" * 11]
)
def test_invalid_symbol_returns_400(api_url, authenticated_client, provider, symbol):
    response = authenticated_client.post(
        api_url("watchlist-list"), {"symbol": symbol}, format="json"
    )

    assert response.status_code == 400
    assert set(response.json()) == {"code", "error"}
    assert response.json()["code"] == "invalid_symbol"
    assert response.json()["error"] in {
        "Symbol должен быть строкой",
        "Symbol должен содержать от 1 до 20 символов",
    }
    assert WatchlistItem.objects.count() == 0
    provider.symbol_exists.assert_not_called()


@pytest.mark.parametrize("data", [{}, [], {"user": 1}])
def test_missing_symbol_or_wrong_body_shape_returns_compact_error(
    api_url, authenticated_client, provider, data
):
    response = authenticated_client.post(api_url("watchlist-list"), data, format="json")

    assert response.status_code == 400
    assert set(response.json()) == {"error", "code"}
    assert response.json()["code"] == "invalid_symbol"
    assert response.json()["error"].startswith("Передайте JSON-объект с полем symbol.")
    if isinstance(data, dict):
        assert "symbol:" in response.json()["error"]
    assert WatchlistItem.objects.count() == 0
    provider.symbol_exists.assert_not_called()


def test_provider_failure_returns_503(api_url, authenticated_client, provider):
    provider.symbol_exists.side_effect = ProviderUnavailableError("Ошибка API биржи")

    response = authenticated_client.post(
        api_url("watchlist-list"), {"symbol": "BTC"}, format="json"
    )

    assert response.status_code == 503
    assert response.json() == {
        "code": "provider_unavailable",
        "error": "Провайдер временно недоступен. Повторите запрос позже.",
    }
    assert WatchlistItem.objects.count() == 0


def test_creation_uses_configured_provider_factory(
    api_url, authenticated_client, settings, monkeypatch, provider
):
    settings.EXCHANGE_PROVIDER = "coinmarketcap"
    settings.COINMARKETCAP_API_KEY = "test-key"
    factory = Mock(return_value=provider)
    monkeypatch.setattr("provider_factory.create_provider", factory)

    response = authenticated_client.post(
        api_url("watchlist-list"), {"symbol": "BTC"}, format="json"
    )

    assert response.status_code == 201
    factory.assert_called_once_with("coinmarketcap", api_key="test-key")
    provider.symbol_exists.assert_called_once_with("BTC")


def test_same_symbol_is_allowed_for_another_user(
    authenticated_client, user, other_user
):
    other_item = WatchlistItem.objects.create(user=other_user, symbol="BTC")

    response = authenticated_client.post(
        "/api/v1/watchlist/", {"symbol": "BTC"}, format="json"
    )

    assert response.status_code == 201
    assert WatchlistItem.objects.filter(user=user, symbol="BTC").exists()
    assert WatchlistItem.objects.filter(pk=other_item.pk, user=other_user).exists()


@pytest.mark.parametrize("user", [False, True], indirect=True, ids=["user", "staff"])
def test_list_is_paginated_ordered_and_isolated(
    authenticated_client, user, other_user, monkeypatch, provider
):
    own_items = [
        WatchlistItem.objects.create(user=user, symbol=f"COIN{index}")
        for index in range(23)
    ]
    WatchlistItem.objects.bulk_create(
        [WatchlistItem(user=other_user, symbol=f"OTHER{index}") for index in range(25)]
    )
    list_items = Mock(wraps=services.list_watchlist_items)
    monkeypatch.setattr(services, "list_watchlist_items", list_items)

    response = authenticated_client.get(
        "/api/v1/watchlist/",
        {"user": other_user.pk, "user_id": other_user.pk, "ordering": "-id"},
    )

    assert response.status_code == 200
    first = response.json()
    assert set(first) == {"count", "next", "previous", "results"}
    assert first["count"] == 23
    assert first["previous"] is None
    assert len(first["results"]) == 10
    second_response = authenticated_client.get(first["next"])
    assert second_response.status_code == 200
    second = second_response.json()
    assert second["count"] == 23
    assert second["next"] is not None
    assert len(second["results"]) == 10
    third_response = authenticated_client.get(second["next"])
    assert third_response.status_code == 200
    third = third_response.json()
    assert third["count"] == 23 and third["next"] is None
    assert len(third["results"]) == 3
    assert first["results"] + second["results"] + third["results"] == [
        {"id": item.pk, "symbol": item.symbol} for item in own_items
    ]
    repeated = authenticated_client.get("/api/v1/watchlist/").json()
    assert repeated["results"] == first["results"]
    assert all(call.kwargs == {"user": user} for call in list_items.call_args_list)
    assert list_items.call_count == 4
    provider.symbol_exists.assert_not_called()


@pytest.mark.parametrize("item_count", [1, 10, 20])
def test_list_with_jwt_uses_three_queries_and_excludes_other_users(
    authenticated_client, user, other_user, django_assert_num_queries, item_count
):
    # Чередуем владельцев и повторяем символы для проверки фильтрации по пользователю.
    own_items = []
    for index in range(item_count):
        WatchlistItem.objects.create(user=other_user, symbol=f"COIN{index}")
        own_items.append(WatchlistItem.objects.create(user=user, symbol=f"COIN{index}"))

    with django_assert_num_queries(3):
        response = authenticated_client.get("/api/v1/watchlist/")
        assert response.status_code == 200
        body = response.json()
        assert body["count"] == item_count
        assert (body["next"] is not None) == (item_count > 10)
        assert body["previous"] is None
        assert body["results"] == [
            {"id": item.pk, "symbol": item.symbol} for item in own_items[:10]
        ]


def test_empty_list_does_not_include_other_user(authenticated_client, other_user):
    WatchlistItem.objects.create(user=other_user, symbol="BTC")

    response = authenticated_client.get("/api/v1/watchlist/")

    assert response.status_code == 200
    assert response.json() == {
        "count": 0,
        "next": None,
        "previous": None,
        "results": [],
    }


@pytest.mark.parametrize("user", [False, True], indirect=True, ids=["user", "staff"])
def test_delete_own_item_uses_service(
    authenticated_client, user, monkeypatch, provider
):
    item = WatchlistItem.objects.create(user=user, symbol="BTC")
    remove_item = Mock(wraps=services.remove_watchlist_item)
    monkeypatch.setattr(services, "remove_watchlist_item", remove_item)

    response = authenticated_client.delete(f"/api/v1/watchlist/{item.pk}/")

    assert response.status_code == 204
    assert response.content == b""
    assert not WatchlistItem.objects.filter(pk=item.pk).exists()
    remove_item.assert_called_once_with(user=user, item_id=str(item.pk))
    provider.symbol_exists.assert_not_called()
    repeated = authenticated_client.delete(f"/api/v1/watchlist/{item.pk}/")
    assert repeated.status_code == 404
    assert repeated.json()["code"] == "watchlist_item_not_found"


@pytest.mark.parametrize("user", [False, True], indirect=True, ids=["user", "staff"])
def test_foreign_and_missing_delete_are_identical(
    authenticated_client, user, other_user
):
    own_item = WatchlistItem.objects.create(user=user, symbol="ETH")
    other_item = WatchlistItem.objects.create(user=other_user, symbol="BTC")

    foreign = authenticated_client.delete(
        f"/api/v1/watchlist/{other_item.pk}/?user={other_user.pk}&user_id={other_user.pk}",
        {"user": other_user.pk, "user_id": other_user.pk},
        format="json",
    )
    missing = authenticated_client.delete(f"/api/v1/watchlist/{other_item.pk + 1000}/")

    assert foreign.status_code == missing.status_code == 404
    assert (
        foreign.json()
        == missing.json()
        == {
            "code": "watchlist_item_not_found",
            "error": "Запись списка отслеживания не найдена",
        }
    )
    assert WatchlistItem.objects.filter(pk=own_item.pk).exists()
    assert WatchlistItem.objects.filter(pk=other_item.pk, user=other_user).exists()


@pytest.mark.parametrize("method", ["get", "put", "patch"])
def test_detail_operations_other_than_delete_are_unavailable(
    authenticated_client, user, method
):
    item = WatchlistItem.objects.create(user=user, symbol="BTC")

    response = getattr(authenticated_client, method)(
        f"/api/v1/watchlist/{item.pk}/", {"symbol": "ETH"}, format="json"
    )

    assert response.status_code == 405
    item.refresh_from_db()
    assert item.symbol == "BTC"


@pytest.mark.parametrize("route", ["snapshots", "snapshot_detail", "coins"])
def test_crypt6_endpoints_still_allow_anonymous_access(api_client, route):
    snapshot = Snapshot.objects.create()
    paths = {
        "snapshots": "/api/v1/snapshots/",
        "snapshot_detail": f"/api/v1/snapshots/{snapshot.pk}/",
        "coins": "/api/v1/coins/",
    }

    response = api_client.get(paths[route])

    assert response.status_code == 200
    assert response.renderer_context["request"].user.is_anonymous


def test_api_root_contains_watchlist(api_client):
    response = api_client.get("/api/v1/")

    assert response.status_code == 200
    assert set(response.json()) == {"snapshots", "coins", "watchlist", "portfolio"}
    assert urlsplit(response.json()["watchlist"]).path == "/api/v1/watchlist/"
    assert urlsplit(response.json()["portfolio"]).path == "/api/v1/portfolio/"
