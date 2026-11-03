from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import pytest
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from crypto.models import CoinPrice, Snapshot
from crypto.views import SnapshotViewSet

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


def test_api_root_links_to_snapshot_coin_and_watchlist_lists(api_client):
    response = api_client.get("/api/v1/", HTTP_ACCEPT="application/json")

    assert response.status_code == 200
    assert set(response.json()) == {"snapshots", "coins", "watchlist"}
    snapshots_url = response.json()["snapshots"]
    assert urlsplit(snapshots_url).path == "/api/v1/snapshots/"
    assert api_client.get(snapshots_url).status_code == 200
    coins_url = response.json()["coins"]
    assert urlsplit(coins_url).path == "/api/v1/coins/"
    assert api_client.get(coins_url).status_code == 200
    watchlist_url = response.json()["watchlist"]
    assert urlsplit(watchlist_url).path == "/api/v1/watchlist/"
    assert api_client.get(watchlist_url).status_code == 401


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
