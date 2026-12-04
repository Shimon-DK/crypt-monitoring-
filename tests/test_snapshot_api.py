import re
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
from django.core.cache import caches
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext
from django.utils.cache import get_cache_key
from django_redis.cache import RedisCache
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from crypto import analytics_cache
from crypto.models import CoinPrice, Snapshot
from crypto.snapshot_cache import REVISION_META
from crypto.views import SnapshotViewSet
from test_support.isolation import docker

pytestmark = pytest.mark.django_db


@pytest.fixture
def api_client():
    return APIClient()


@pytest.fixture(params=["anonymous", "user", "staff"])
def role_client(api_client, django_user_model, request):
    if request.param != "anonymous":
        user = django_user_model.objects.create_user(
            username="snapshot_reader", is_staff=request.param == "staff"
        )
        token = RefreshToken.for_user(user).access_token
        api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return api_client


@pytest.fixture
def snapshot():
    return Snapshot.objects.create(created_at=datetime(2026, 10, 6, 12, 0, tzinfo=UTC))


def create_coin(snapshot, **overrides):
    values = {
        "name": "Bitcoin",
        "symbol": "bTc",
        "price": 100.5,
        "change_24h": -2.5,
        "total_volume": 1_000.0,
        "market_cap": 10_000.0,
    }
    values.update(overrides)
    return CoinPrice.objects.create(snapshot=snapshot, **values)


def test_api_root_links_to_snapshot_coin_watchlist_and_portfolio_lists(api_client):
    response = api_client.get("/api/v1/", HTTP_ACCEPT="application/json")

    assert response.status_code == 200
    assert set(response.json()) == {"snapshots", "coins", "watchlist", "portfolio"}
    snapshots_url = response.json()["snapshots"]
    assert urlsplit(snapshots_url).path == "/api/v1/snapshots/"
    assert api_client.get(snapshots_url).status_code == 200
    coins_url = response.json()["coins"]
    assert urlsplit(coins_url).path == "/api/v1/coins/"
    assert api_client.get(coins_url).status_code == 200
    watchlist_url = response.json()["watchlist"]
    assert urlsplit(watchlist_url).path == "/api/v1/watchlist/"
    assert api_client.get(watchlist_url).status_code == 401
    portfolio_url = response.json()["portfolio"]
    assert urlsplit(portfolio_url).path == "/api/v1/portfolio/"
    assert api_client.get(portfolio_url).status_code == 401


@pytest.mark.parametrize("route", ["root", "list", "detail"])
def test_browsable_api_html_renders(api_url, api_client, snapshot, route):
    paths = {
        "root": api_url("api-root"),
        "list": api_url("snapshot-list"),
        "detail": api_url("snapshot-detail", pk=snapshot.pk),
    }

    response = api_client.get(paths[route], HTTP_ACCEPT="text/html")

    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/html")
    assert b"<html" in response.content
    assert response.accepted_renderer.format == "api"


def test_empty_snapshot_list_is_paginated(api_url, api_client):
    response = api_client.get(api_url("snapshot-list"))

    assert response.status_code == 200
    assert response.json() == {
        "count": 0,
        "next": None,
        "previous": None,
        "results": [],
    }


@pytest.mark.parametrize("snapshot_count", [1, 10, 20])
def test_nonempty_snapshot_list_uses_two_queries_without_loading_prices(
    api_url, api_client, snapshot, django_assert_num_queries, snapshot_count
):
    snapshots = [snapshot] + [
        Snapshot.objects.create(
            created_at=snapshot.created_at + timedelta(minutes=index)
        )
        for index in range(1, snapshot_count)
    ]
    for item in snapshots:
        create_coin(item)

    with django_assert_num_queries(2) as queries:
        response = api_client.get(api_url("snapshot-list"))
        assert response.status_code == 200
        body = response.json()
        assert body["count"] == snapshot_count
        assert (body["next"] is not None) == (snapshot_count > 10)
        assert body["previous"] is None
        assert body["results"] == [
            {
                "id": item.pk,
                "created_at": item.created_at.isoformat().replace("+00:00", "Z"),
            }
            for item in list(reversed(snapshots))[:10]
        ]

    assert "COUNT(" in queries.captured_queries[0]["sql"]
    assert all("crypto_snapshot" in query["sql"] for query in queries.captured_queries)
    assert all(
        "crypto_coinprice" not in query["sql"] for query in queries.captured_queries
    )


def test_snapshot_pages_use_ten_items_and_deterministic_newest_first_order(
    api_url,
    api_client,
):
    base_time = datetime(2026, 10, 6, 12, 0, tzinfo=UTC)
    snapshots = [
        Snapshot.objects.create(created_at=base_time + timedelta(minutes=index % 5))
        for index in reversed(range(25))
    ]
    create_coin(snapshots[0])
    expected_ids = [
        item.pk
        for item in sorted(
            snapshots, key=lambda item: (item.created_at, item.pk), reverse=True
        )
    ]

    first_response = api_client.get(api_url("snapshot-list"))
    assert first_response.status_code == 200
    first_page = first_response.json()
    assert set(first_page) == {"count", "next", "previous", "results"}
    assert first_page["count"] == 25
    assert first_page["previous"] is None
    assert first_page["next"] is not None
    assert len(first_page["results"]) == 10

    second_response = api_client.get(first_page["next"])
    assert second_response.status_code == 200
    second_page = second_response.json()
    assert second_page["count"] == 25
    assert second_page["next"] is not None
    assert second_page["previous"] is not None
    assert len(second_page["results"]) == 10
    third_response = api_client.get(second_page["next"])
    assert third_response.status_code == 200
    third_page = third_response.json()
    assert third_page["next"] is None
    assert len(third_page["results"]) == 5

    items = first_page["results"] + second_page["results"] + third_page["results"]
    assert all(set(item) == {"id", "created_at"} for item in items)
    assert [item["id"] for item in items] == expected_ids
    assert api_client.get(second_page["previous"]).json() == first_page


@pytest.mark.parametrize("ordering", ["total_market_cap", "-total_market_cap"])
@pytest.mark.parametrize("filtered", [False, True])
def test_capitalization_pages_count_filtered_snapshots_without_price_aggregation(
    api_url,
    api_client,
    django_user_model,
    django_assert_num_queries,
    monkeypatch,
    ordering,
    filtered,
):
    timestamp = datetime(2026, 10, 6, 12, tzinfo=UTC)
    snapshots = [
        Snapshot.objects.create(created_at=timestamp + timedelta(minutes=index % 3))
        for index in range(25)
    ]
    caps = {}
    for index, item in enumerate(snapshots):
        cap = float(index % 4)
        caps[item.pk] = 0.0 if index % 5 == 0 else cap * 3
        if index % 5:
            create_coin(item, market_cap=cap)
            create_coin(item, symbol="ETH", market_cap=cap * 2)
    selected = snapshots
    if filtered:
        # Preserve constraints on the input queryset, rather than counting all rows.
        selected = [
            item
            for item in snapshots[1:]
            if item.created_at >= timestamp + timedelta(minutes=1)
        ]
        monkeypatch.setattr(
            SnapshotViewSet,
            "queryset",
            Snapshot.objects.filter(
                pk__in=[item.pk for item in snapshots[1:]],
                created_at__gte=timestamp + timedelta(minutes=1),
            ),
        )
    expected = sorted(
        selected,
        key=lambda item: (caps[item.pk], item.pk),
        reverse=ordering.startswith("-"),
    )
    api_client.force_authenticate(user=django_user_model.objects.create_user("reader"))
    url = api_url("snapshot-list") + "?ordering=" + ordering
    pages = []
    for offset in range(0, len(expected), 10):
        with django_assert_num_queries(2) as queries:
            response = api_client.get(url)
        assert response.status_code == 200
        body = response.json()
        assert set(body) == {"count", "next", "previous", "results"}
        assert body["count"] == len(expected)
        assert [row["id"] for row in body["results"]] == [
            item.pk for item in expected[offset : offset + 10]
        ]
        assert all(set(row) == {"id", "created_at"} for row in body["results"])
        assert (body["previous"] is not None) == (offset > 0)
        assert (body["next"] is not None) == (offset + 10 < len(expected))
        count_sql = queries.captured_queries[0]["sql"].upper()
        assert "COUNT(" in count_sql
        assert "CRYPTO_SNAPSHOT" in count_sql
        assert all(
            part not in count_sql
            for part in ("CRYPTO_COINPRICE", "JOIN", "GROUP BY", "SUM(")
        )
        assert ("WHERE" in count_sql) == filtered
        assert "SUM(" in queries.captured_queries[1]["sql"]
        pages.append(body)
        url = body["next"]
    assert len(pages) == (len(expected) + 9) // 10
    assert api_client.get(pages[-1]["previous"]).json() == pages[-2]
    last = api_client.get(
        api_url("snapshot-list"), {"ordering": ordering, "page": "last"}
    )
    assert last.json()["results"] == pages[-1]["results"]
    invalid = api_client.get(
        api_url("snapshot-list"), {"ordering": ordering, "page": len(pages) + 1}
    )
    assert invalid.status_code == 404


@pytest.mark.parametrize("ordering", ["total_market_cap", "-total_market_cap"])
def test_empty_capitalization_page_needs_only_snapshot_count(
    api_url, api_client, django_assert_num_queries, ordering
):
    with django_assert_num_queries(1) as queries:
        response = api_client.get(api_url("snapshot-list"), {"ordering": ordering})
    assert response.status_code == 200
    assert response.json() == {
        "count": 0,
        "next": None,
        "previous": None,
        "results": [],
    }
    sql = queries.captured_queries[0]["sql"].upper()
    assert "COUNT(" in sql
    assert all(
        part not in sql for part in ("CRYPTO_COINPRICE", "JOIN", "GROUP BY", "SUM(")
    )


@pytest.mark.parametrize("page", ["0", "-1", "invalid", "999"])
def test_invalid_snapshot_page_returns_404(api_url, api_client, snapshot, page):
    response = api_client.get(api_url("snapshot-list"), {"page": page})

    assert response.status_code == 404


def test_snapshot_detail_returns_only_its_prices_with_exact_fields(
    api_url, api_client, snapshot
):
    first = create_coin(snapshot)
    second = create_coin(snapshot, name="Ethereum", symbol="ETH", price=0.0)
    create_coin(Snapshot.objects.create(), price=999.0)

    response = api_client.get(api_url("snapshot-detail", pk=snapshot.pk))

    assert response.status_code == 200
    data = response.json()
    assert set(data) == {"id", "created_at", "prices"}
    assert data["id"] == snapshot.pk
    assert data["created_at"] == "2026-10-06T12:00:00Z"
    assert len(data["prices"]) == 2
    assert {price["id"]: price for price in data["prices"]} == {
        first.pk: {
            "id": first.pk,
            "name": "Bitcoin",
            "symbol": "bTc",
            "price": 100.5,
            "change_24h": -2.5,
            "total_volume": 1_000.0,
            "market_cap": 10_000.0,
        },
        second.pk: {
            "id": second.pk,
            "name": "Ethereum",
            "symbol": "ETH",
            "price": 0.0,
            "change_24h": -2.5,
            "total_volume": 1_000.0,
            "market_cap": 10_000.0,
        },
    }


def test_snapshot_detail_without_prices_returns_empty_list(
    api_url, api_client, snapshot
):
    response = api_client.get(api_url("snapshot-detail", pk=snapshot.pk))

    assert response.status_code == 200
    assert response.json() == {
        "id": snapshot.pk,
        "created_at": "2026-10-06T12:00:00Z",
        "prices": [],
    }


def test_unknown_snapshot_returns_404(api_client):
    response = api_client.get("/api/v1/snapshots/2147483647/")

    assert response.status_code == 404


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_forbidden_methods_leave_snapshots_and_prices_unchanged(
    api_url, role_client, snapshot, method
):
    create_coin(snapshot)
    create_coin(Snapshot.objects.create(), symbol="ETH")
    snapshots_before = list(Snapshot.objects.order_by("id").values())
    prices_before = list(CoinPrice.objects.order_by("id").values())
    path = (
        api_url("snapshot-list")
        if method == "post"
        else api_url("snapshot-detail", pk=snapshot.pk)
    )

    response = getattr(role_client, method)(
        path, {"created_at": "2027-01-01T00:00:00Z"}, format="json"
    )

    assert response.status_code == 405
    assert list(Snapshot.objects.order_by("id").values()) == snapshots_before
    assert list(CoinPrice.objects.order_by("id").values()) == prices_before


@pytest.mark.parametrize("method", ["get", "head", "options"])
@pytest.mark.parametrize("detail", [False, True])
def test_read_methods_are_allowed_for_every_role(
    api_url, role_client, snapshot, method, detail
):
    path = (
        api_url("snapshot-detail", pk=snapshot.pk)
        if detail
        else api_url("snapshot-list")
    )

    response = getattr(role_client, method)(path)

    assert response.status_code == 200
    assert set(response["Allow"].split(", ")) == {"GET", "HEAD", "OPTIONS"}


@pytest.mark.parametrize("coin_count", [1, 10, 100])
def test_nested_detail_uses_two_queries_regardless_of_price_count(
    api_url, api_client, snapshot, django_assert_num_queries, coin_count
):
    CoinPrice.objects.bulk_create(
        [
            CoinPrice(
                snapshot=snapshot,
                name=f"Coin {index}",
                symbol=f"C{index}",
                price=0.0,
                change_24h=0.0,
                total_volume=0.0,
                market_cap=0.0,
            )
            for index in range(coin_count)
        ]
    )

    with django_assert_num_queries(2):
        response = api_client.get(api_url("snapshot-detail", pk=snapshot.pk))
        assert response.status_code == 200
        prices = response.json()["prices"]
        assert len(prices) == coin_count
        assert {price["symbol"] for price in prices} == {
            f"C{index}" for index in range(coin_count)
        }


def detail_cache_key(response, method="GET"):
    return get_cache_key(
        response.wsgi_request, "snapshot-detail:v1", method, cache=caches["analytics"]
    )


def test_detail_miss_hit_zero_sql_and_real_ttl(
    api_url, api_client, snapshot, django_assert_num_queries
):
    create_coin(snapshot)
    url = api_url("snapshot-detail", pk=snapshot.pk)
    with django_assert_num_queries(2):
        miss = api_client.get(url, HTTP_ACCEPT="application/json")
    backend: RedisCache = caches["analytics"]
    key = detail_cache_key(miss)
    assert key and backend.get(key).content == miss.content
    assert 3590 <= backend.ttl(key) <= 3600
    backend.expire(key, 100)
    with django_assert_num_queries(0):
        hit = api_client.get(url, HTTP_ACCEPT="application/json")
    assert hit.status_code == 200 and hit.json() == miss.json()
    assert hit.content == miss.content and backend.ttl(key) <= 100
    assert hit["Content-Type"] == "application/json"
    assert {"Accept", "X-Crypt-Cache-Revision"} <= set(hit["Vary"].split(", "))
    assert "max-age=3600" in hit["Cache-Control"]
    assert "private" in hit["Cache-Control"] and "no-cache" in hit["Cache-Control"]


def test_detail_cache_is_per_id_and_list_is_not_cached(
    api_url, api_client, snapshot, django_assert_num_queries
):
    other = Snapshot.objects.create()
    for row in (snapshot, other):
        with django_assert_num_queries(2):
            assert (
                api_client.get(api_url("snapshot-detail", pk=row.pk)).json()["id"]
                == row.pk
            )
    for row in (snapshot, other):
        with django_assert_num_queries(0):
            assert (
                api_client.get(api_url("snapshot-detail", pk=row.pk)).json()["id"]
                == row.pk
            )
    with django_assert_num_queries(2):
        assert api_client.get(api_url("snapshot-list")).status_code == 200


def test_404_is_not_cached(api_url, api_client, django_assert_num_queries):
    url = api_url("snapshot-detail", pk=2147483647)
    for _ in range(2):
        with django_assert_num_queries(1):
            response = api_client.get(url)
        assert response.status_code == 404
    Snapshot.objects.create(pk=2147483647)
    with django_assert_num_queries(2):
        assert api_client.get(url).status_code == 200


@pytest.mark.parametrize("html_first", [False, True])
def test_accept_separates_json_and_uncached_browsable_api(
    api_url, api_client, snapshot, html_first, django_assert_num_queries
):
    url = api_url("snapshot-detail", pk=snapshot.pk)
    accepts = (
        ["text/html", "application/json"]
        if html_first
        else ["application/json", "text/html"]
    )
    responses = {accept: api_client.get(url, HTTP_ACCEPT=accept) for accept in accepts}
    html, json_response = responses["text/html"], responses["application/json"]
    assert html.status_code == json_response.status_code == 200
    assert b"<html" in html.content and "no-store" in html["Cache-Control"]
    assert json_response.json()["id"] == snapshot.pk
    # HTML может установить CSRF cookie; отдельный клиент повторяет исходный JSON.
    client = APIClient()
    if html_first:
        client.cookies = api_client.cookies
    with django_assert_num_queries(0):
        hit = client.get(url, HTTP_ACCEPT="application/json")
    assert hit.content == json_response.content
    json_key = detail_cache_key(json_response)
    html_key = detail_cache_key(html)
    assert json_key != html_key and caches["analytics"].get(html_key) is None


def test_client_cannot_reuse_old_revision_or_spoof_new_key(
    api_url, api_client, snapshot, django_assert_num_queries
):
    coin = create_coin(snapshot)
    url = api_url("snapshot-detail", pk=snapshot.pk)
    first = api_client.get(url)
    old_revision = first.wsgi_request.META[REVISION_META]
    assert old_revision != "attacker"
    assert analytics_cache.invalidate_analytics()
    coin.price = 999
    coin.save()
    with CaptureQueriesContext(connection) as queries:
        current = api_client.get(url, HTTP_X_CRYPT_CACHE_REVISION=old_revision)
    assert current.json()["prices"][0]["price"] == 999
    assert len(queries) == 2
    assert detail_cache_key(first) != detail_cache_key(current)
    with django_assert_num_queries(0):
        hit = api_client.get(url, HTTP_X_CRYPT_CACHE_REVISION="another-attacker")
    assert hit.json() == current.json()


def test_accept_parameters_are_really_part_of_cache_key(
    api_url, api_client, snapshot, django_assert_num_queries
):
    url = api_url("snapshot-detail", pk=snapshot.pk)
    responses = []
    for accept in ("application/json", "application/json; indent=4"):
        with django_assert_num_queries(2):
            miss = api_client.get(url, HTTP_ACCEPT=accept)
        with django_assert_num_queries(0):
            hit = api_client.get(url, HTTP_ACCEPT=accept)
        assert hit.content == miss.content
        responses.append(hit)
    assert responses[0].json() == responses[1].json()
    assert responses[0].content != responses[1].content
    assert detail_cache_key(responses[0]) != detail_cache_key(responses[1])


def test_browsable_html_does_not_share_user_or_csrf_content(
    api_url, snapshot, django_user_model
):
    url = api_url("snapshot-detail", pk=snapshot.pk)
    tokens = []
    responses = []
    for username in ("first_detail_reader", "second_detail_reader"):
        client = APIClient()
        client.force_authenticate(django_user_model.objects.create_user(username))
        response = client.get(url, HTTP_ACCEPT="text/html")
        assert response.status_code == 200
        responses.append((username, response))
        token = re.search(rb'"csrfToken": "([^"]+)"', response.content)
        assert token and len(token[1]) == 64
        tokens.append(token[1])
    assert tokens[0] != tokens[1]
    for username, response in responses:
        assert username.encode() in response.content
        assert "no-store" in response["Cache-Control"]


def test_warm_detail_is_public_for_all_roles(
    api_url, role_client, snapshot, django_assert_num_queries
):
    url = api_url("snapshot-detail", pk=snapshot.pk)
    first = role_client.get(url)
    # JWT по-прежнему проверяет пользователя; данные снимка повторно не читаются.
    authentication_queries = int(bool(role_client._credentials))
    with django_assert_num_queries(authentication_queries):
        hit = role_client.get(url)
    assert hit.status_code == 200 and hit.json() == first.json()


@pytest.mark.parametrize("authentication", ["jwt", "session"])
def test_public_detail_cache_does_not_leak_between_authenticated_readers(
    api_url, snapshot, django_user_model, authentication
):
    url = api_url("snapshot-detail", pk=snapshot.pk)
    public = APIClient().get(url, HTTP_ACCEPT="application/json")
    clients = []
    users = []
    for index in range(2):
        user = django_user_model.objects.create_user(
            username=f"detail_partition_{index}", password="test-only-password"
        )
        client = APIClient()
        if authentication == "jwt":
            token = RefreshToken.for_user(user).access_token
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        else:
            assert client.login(username=user.username, password="test-only-password")
        clients.append(client)
        users.append(user)

    def fetch(index, expected_data_queries):
        with CaptureQueriesContext(connection) as queries:
            response = clients[index].get(url, HTTP_ACCEPT="application/json")
        assert response.status_code == 200
        assert response.renderer_context["request"].user.pk == users[index].pk
        data_queries = [
            row
            for row in queries.captured_queries
            if '"crypto_snapshot"' in row["sql"] or '"crypto_coinprice"' in row["sql"]
        ]
        assert len(data_queries) == expected_data_queries
        return response

    responses = [fetch(index, 0) for index in range(2)]
    header = "HTTP_AUTHORIZATION" if authentication == "jwt" else "HTTP_COOKIE"
    other_header = "HTTP_COOKIE" if authentication == "jwt" else "HTTP_AUTHORIZATION"
    assert (
        responses[0].wsgi_request.META[header] != responses[1].wsgi_request.META[header]
    )
    assert all(
        not response.wsgi_request.META.get(other_header) for response in responses
    )
    assert responses[0].json() == responses[1].json() == public.json()
    for index in range(2):
        assert fetch(index, 0).content == public.content


@pytest.mark.parametrize("method", ["get", "head"])
def test_warm_detail_keeps_throttling_and_head(
    api_url, api_client, snapshot, method, django_assert_num_queries
):
    url = api_url("snapshot-detail", pk=snapshot.pk)
    first = api_client.get(url)
    for _ in range(4):
        with django_assert_num_queries(0):
            response = getattr(api_client, method)(url)
        assert response.status_code == 200
        if method == "head":
            assert response.content == b""
            assert response["Content-Type"] == first["Content-Type"]
    with django_assert_num_queries(0):
        denied = getattr(api_client, method)(url)
    assert denied.status_code == 429 and "Retry-After" in denied


def test_cold_head_does_not_replace_get_and_options_bypasses_cache(
    api_url, api_client, snapshot, django_assert_num_queries
):
    url = api_url("snapshot-detail", pk=snapshot.pk)
    head = api_client.head(url)
    assert head.status_code == 200 and head.content == b""
    with django_assert_num_queries(2):
        response = api_client.get(url)
    assert response.status_code == 200 and response.json()["id"] == snapshot.pk
    options = api_client.options(url)
    assert options.status_code == 200 and "renders" in options.json()


def test_warm_cache_still_checks_authentication_and_permissions(
    api_url, api_client, snapshot, monkeypatch
):
    from rest_framework.permissions import IsAdminUser

    url = api_url("snapshot-detail", pk=snapshot.pk)
    assert api_client.get(url).status_code == 200
    assert api_client.get(url, HTTP_AUTHORIZATION="Bearer invalid").status_code == 401
    monkeypatch.setattr(SnapshotViewSet, "permission_classes", (IsAdminUser,))
    assert api_client.get(url).status_code == 401


@pytest.mark.parametrize("error", [RedisConnectionError, RedisTimeoutError])
@pytest.mark.parametrize("operation", ["revision", "read", "page", "write"])
def test_analytics_failure_falls_back_without_page_cache(
    api_url,
    api_client,
    snapshot,
    monkeypatch,
    django_assert_num_queries,
    operation,
    error,
):
    url = api_url("snapshot-detail", pk=snapshot.pk)
    backend: RedisCache = caches["analytics"]
    if operation in ("revision", "page"):
        assert api_client.get(url).status_code == 200
    if operation == "revision":
        client = backend.client.get_client(write=True)
        original_get = client.get

        def failing_state_get(key):
            if str(key) == backend.make_key(analytics_cache.STATE_KEY):
                raise error("owned failure")
            return original_get(key)

        monkeypatch.setattr(client, "get", failing_state_get)
    else:
        client = backend.client.get_client(write=True)
        if operation == "page":
            original_get = client.get

            def failing_page_get(key):
                if ".cache_page." in str(key):
                    raise error("owned failure")
                return original_get(key)

            monkeypatch.setattr(client, "get", failing_page_get)
        else:
            monkeypatch.setattr(
                client,
                "get" if operation == "read" else "set",
                Mock(side_effect=error("owned failure")),
            )
    for _ in range(2):
        with django_assert_num_queries(2):
            response = api_client.get(url)
        assert response.status_code == 200 and response.json()["id"] == snapshot.pk
    if operation == "revision":
        assert "no-store" in response["Cache-Control"]


def test_default_cache_failure_is_fail_closed_on_warm_detail(
    api_url, api_client, snapshot, monkeypatch, caplog
):
    url = api_url("snapshot-detail", pk=snapshot.pk)
    assert api_client.get(url).status_code == 200
    backend: RedisCache = caches["default"]
    client = backend.client.get_client(write=True)
    monkeypatch.setattr(
        client, "get", Mock(side_effect=RedisConnectionError("owned failure"))
    )
    assert api_client.get(url).status_code == 500
    assert "Unexpected API exception" in caplog.text


def test_real_redis_outage_is_fail_closed_before_page_lookup(
    api_url,
    api_client,
    snapshot,
    isolated_services,
    monkeypatch,
    django_assert_num_queries,
):
    url = api_url("snapshot-detail", pk=snapshot.pk)
    assert api_client.get(url).status_code == 200
    revision = Mock(wraps=analytics_cache.get_revision)
    monkeypatch.setattr(analytics_cache, "get_revision", revision)
    isolated_services.verify()
    container_id = isolated_services.containers["redis"]
    docker("pause", container_id)
    try:
        with django_assert_num_queries(0):
            assert api_client.get(url).status_code == 500
        revision.assert_not_called()
    finally:
        docker("unpause", container_id)
    with django_assert_num_queries(0):
        assert api_client.get(url).status_code == 200


@pytest.mark.parametrize("error", [DatabaseError, RuntimeError])
def test_detail_does_not_hide_database_or_programming_errors(
    api_url, api_client, snapshot, monkeypatch, error, caplog
):
    monkeypatch.setattr(
        SnapshotViewSet, "get_object", Mock(side_effect=error("synthetic"))
    )
    assert api_client.get(api_url("snapshot-detail", pk=snapshot.pk)).status_code == 500
    assert "Unexpected API exception" in caplog.text


def test_lost_revision_makes_existing_detail_pages_unreachable(
    api_url, api_client, snapshot, django_assert_num_queries
):
    coin = create_coin(snapshot)
    url = api_url("snapshot-detail", pk=snapshot.pk)
    first = api_client.get(url)
    # Удаляем только известный ключ состояния в собственном Redis runner.
    analytics_cache._connection().delete(analytics_cache._key())
    coin.price = 123
    coin.save()
    with django_assert_num_queries(2):
        current = api_client.get(url)
    assert current.json()["prices"][0]["price"] == 123
    assert detail_cache_key(first) != detail_cache_key(current)


def test_detail_pages_exist_only_in_analytics_database(
    api_url, api_client, snapshot, isolated_services
):
    with ExitStack() as stack:
        clients = [
            stack.enter_context(Redis.from_url(isolated_services.redis_url(n)))
            for n in range(5)
        ]
        sentinel = "crypt13-detail-owned-sentinel"
        try:
            for client in clients:
                client.set(sentinel, "preserved")
            before = [
                {key: client.dump(key) for key in client.scan_iter()}
                for client in clients[:3]
            ]
            response = api_client.get(api_url("snapshot-detail", pk=snapshot.pk))
            key = caches["analytics"].make_key(detail_cache_key(response))
            assert clients[4].exists(key)
            assert all(not client.exists(key) for client in clients[:4])
            after = [
                {key: client.dump(key) for key in client.scan_iter()}
                for client in clients[:3]
            ]
            assert before == after
            assert all(client.get(sentinel) == b"preserved" for client in clients)
        finally:
            for client in clients:
                client.delete(sentinel)
