import json
from base64 import b64decode, b64encode
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient
from rest_framework.utils.urls import replace_query_param

from crypto.models import CoinPrice, Snapshot

pytestmark = pytest.mark.django_db
TIMESTAMP = datetime(2026, 10, 1, 12, tzinfo=UTC)


def coin(snapshot, symbol="BTC", name="Bitcoin", price=100.0, market_cap=10.0):
    return CoinPrice.objects.create(
        snapshot=snapshot,
        symbol=symbol,
        name=name,
        price=price,
        change_24h=0.0,
        total_volume=100.0,
        market_cap=market_cap,
    )


def collect_pages(client, url, direction="next"):
    seen = set()
    pages = []
    for _ in range(200):
        assert url not in seen, "Курсор повторился"
        seen.add(url)
        response = client.get(url)
        assert response.status_code == 200
        body = response.json()
        assert set(body) == {"next", "previous", "results"}
        assert len(body["results"]) <= 10
        pages.append(body)
        url = body[direction]
        if url is None:
            return pages
    pytest.fail("Обход истории не завершился")


@pytest.fixture
def market():
    snapshot = Snapshot.objects.create(created_at=TIMESTAMP)
    return [
        coin(snapshot),
        coin(snapshot, symbol="WBTC", name="Wrapped Bitcoin", price=150.0),
        coin(snapshot, symbol="ETH", name="Ethereum", price=200.0),
        coin(snapshot, symbol="XBT", name="Bitcoin Cash", price=50.0),
    ]


@pytest.mark.parametrize(
    "search, indices",
    [
        ("bTc", [0, 1]),
        ("bitCOIN", [0, 1, 3]),
        ("wrapped bitcoin", [1]),
        ("ETH", [2]),
        ("", [0, 1, 2, 3]),
        ("unknown", []),
    ],
)
def test_search_is_case_insensitive_and_covers_symbol_and_name(
    api_url, market, search, indices
):
    response = APIClient().get(api_url("coin-history-list"), {"search": search})

    assert response.status_code == 200
    assert [row["id"] for row in response.json()["results"]] == [
        market[i].pk for i in indices
    ]


def test_search_intersects_filterset_and_preserves_symbol_whitespace(api_url, market):
    client = APIClient()
    matched = client.get(
        api_url("coin-history-list"),
        {
            "search": "bitcoin",
            "symbol": "btc",
            "min_price": "100",
            "max_price": "100",
        },
    )
    assert matched.status_code == 200
    assert [row["id"] for row in matched.json()["results"]] == [market[0].pk]
    assert client.get("/api/v1/coins/?symbol=%20BTC%20").json()["results"] == []
    repeated = client.get(api_url("coin-history-list") + "?symbol=WBTC&symbol=BTC")
    assert [row["id"] for row in repeated.json()["results"]] == [market[0].pk]
    invalid = client.get(api_url("coin-history-list") + "?search=bitcoin&min_price=NaN")
    assert invalid.status_code == 400
    assert invalid.json() == {
        "error": "min_price: Введите конечное число.",
        "code": "validation_error",
    }


@pytest.mark.parametrize(
    "ordering",
    [
        "created_at",
        "-created_at",
        "total_market_cap",
        "-total_market_cap",
        "created_at,-total_market_cap",
        "price",
        "total_market_cap;DROP",
    ],
)
def test_snapshot_ordering_uses_computed_capitalization_without_model_field(
    api_url, ordering
):
    empty = Snapshot.objects.create(created_at=TIMESTAMP)
    zero = Snapshot.objects.create(created_at=TIMESTAMP)
    summed = Snapshot.objects.create(created_at=TIMESTAMP)
    largest = Snapshot.objects.create(created_at=TIMESTAMP - timedelta(days=1))
    coin(zero, market_cap=0.0)
    coin(summed, market_cap=3.0)
    coin(summed, symbol="ETH", market_cap=3.0)
    coin(largest, market_cap=7.0)
    snapshots = [empty, zero, summed, largest]
    caps = {empty.pk: 0.0, zero.pk: 0.0, summed.pk: 6.0, largest.pk: 7.0}
    assert "total_market_cap" not in {
        field.name for field in Snapshot._meta.get_fields()
    }

    if ordering in {"total_market_cap", "-total_market_cap"}:
        expected = sorted(
            snapshots,
            key=lambda item: (caps[item.pk], item.pk),
            reverse=ordering.startswith("-"),
        )
    elif ordering == "created_at,-total_market_cap":
        expected = sorted(
            snapshots, key=lambda item: (item.created_at, -caps[item.pk], item.pk)
        )
    else:
        expected = sorted(
            snapshots,
            key=lambda item: (item.created_at, item.pk),
            reverse=ordering != "created_at",
        )

    with CaptureQueriesContext(connection) as queries:
        response = APIClient().get(api_url("snapshot-list"), {"ordering": ordering})
    assert response.status_code == 200
    assert response.json()["count"] == 4
    assert [row["id"] for row in response.json()["results"]] == [
        item.pk for item in expected
    ]
    assert all(set(row) == {"id", "created_at"} for row in response.json()["results"])
    if "total_market_cap" in ordering.split(
        ","
    ) or "-total_market_cap" in ordering.split(","):
        assert any("SUM(" in query["sql"] for query in queries)
        assert any("crypto_coinprice" in query["sql"] for query in queries)
        count_sql = queries[0]["sql"].upper()
        assert "COUNT(" in count_sql
        assert all(part not in count_sql for part in ("JOIN", "GROUP BY", "SUM("))
    else:
        assert all("crypto_coinprice" not in query["sql"] for query in queries)
    assert len(queries) == 2


def test_cursor_crosses_more_than_a_thousand_equal_timestamps_in_both_directions(
    api_url,
    django_user_model,
):
    first = Snapshot.objects.create(created_at=TIMESTAMP)
    second = Snapshot.objects.create(created_at=TIMESTAMP)
    coins = CoinPrice.objects.bulk_create(
        [
            CoinPrice(
                snapshot=snapshot,
                symbol=f"C{index}",
                name="Coin",
                price=1.0,
                change_24h=0.0,
                total_volume=1.0,
                market_cap=1.0,
            )
            for snapshot in [second, first]
            for index in range(550)
        ]
    )
    expected = sorted(coins, key=lambda item: (item.snapshot_id, item.pk))
    client = APIClient()
    user = django_user_model.objects.create_user(
        username="cursor_reader", is_staff=True, is_superuser=True
    )
    client.force_authenticate(user)

    pages = collect_pages(client, api_url("coin-history-list"))
    ids = [row["id"] for page in pages for row in page["results"]]
    assert ids == [item.pk for item in expected]
    assert len(set(ids)) == 1100 and len(pages) == 110
    backwards = collect_pages(client, pages[-1]["previous"], "previous")
    returned = [row["id"] for page in reversed(backwards) for row in page["results"]]
    assert returned == ids[:-10]


def test_cursor_is_stable_when_rows_before_it_are_deleted_or_inserted(
    api_url,
    django_user_model,
):
    first = Snapshot.objects.create(created_at=TIMESTAMP)
    second = Snapshot.objects.create(created_at=TIMESTAMP)
    early = [coin(first, symbol=f"A{i}") for i in range(5)]
    later = [coin(second, symbol=f"B{i}") for i in range(20)]
    client = APIClient()
    client.force_authenticate(django_user_model.objects.create_user(username="reader"))
    response = client.get(api_url("coin-history-list"))
    assert response.status_code == 200
    page = response.json()
    assert len(page["results"]) == 10
    assert [row["id"] for row in page["results"]] == [
        item.pk for item in early + later[:5]
    ]
    early[0].delete()
    coin(first, symbol="INSERTED")

    remaining = collect_pages(client, page["next"])
    assert [row["id"] for p in remaining for row in p["results"]] == [
        item.pk for item in later[5:]
    ]


@pytest.mark.parametrize(
    "position",
    [
        [],
        ["bad", 1, 1],
        ["2026-10-01T12:00:00", 1, 1],
        [TIMESTAMP.isoformat(), -1, 1],
        [TIMESTAMP.isoformat(), True, 1],
        [TIMESTAMP.isoformat(), 2**63, 1],
        [TIMESTAMP.isoformat(), 1, None],
    ],
)
def test_invalid_composite_cursor_returns_404(api_url, position):
    token = b64encode(urlencode({"p": json.dumps(position)}).encode()).decode()
    response = APIClient().get(api_url("coin-history-list"), {"cursor": token})
    assert response.status_code == 404


def test_coin_ordering_cannot_be_changed_by_request(api_url, market):
    response = APIClient().get(api_url("coin-history-list") + "?ordering=-price")
    assert response.status_code == 200
    assert [row["id"] for row in response.json()["results"]] == [
        item.pk for item in market
    ]


@pytest.mark.parametrize("ordering", ["created_at", "total_market_cap"])
def test_snapshot_detail_keeps_prefetch_without_ordering_aggregation(
    api_url, market, ordering
):
    snapshot_id = market[0].snapshot_id
    with CaptureQueriesContext(connection) as queries:
        response = APIClient().get(
            api_url("snapshot-detail", pk=snapshot_id), {"ordering": ordering}
        )
    assert response.status_code == 200
    assert {row["id"] for row in response.json()["prices"]} == {
        item.pk for item in market
    }
    assert len(queries) == 2
    assert all("SUM(" not in query["sql"] for query in queries)
    assert all("JOIN" not in query["sql"] for query in queries)


def test_invalid_filter_returns_json_for_browsable_api_without_querying_database(
    api_url,
    django_assert_num_queries,
):
    with django_assert_num_queries(0):
        response = APIClient().get(
            api_url("coin-history-list") + "?format=api&min_price=NaN"
        )
    assert response.status_code == 400
    assert response["Content-Type"].startswith("application/json")
    assert response.data == {
        "error": "min_price: Введите конечное число.",
        "code": "validation_error",
    }


@pytest.fixture
def cursor_history(django_user_model):
    client = APIClient()
    client.force_authenticate(
        django_user_model.objects.create_user(username="history_reader")
    )
    rows = []
    for index in range(30):
        snapshot = Snapshot.objects.create(
            created_at=TIMESTAMP + timedelta(minutes=index // 3)
        )
        rows.append(coin(snapshot, price=float(index)))
        rows.append(coin(snapshot, symbol="ETH", name="Ethereum", price=index + 0.5))
    return client, rows


def history_key(row):
    return row.snapshot.created_at, row.snapshot_id, row.pk


def page_ids(page):
    return [row["id"] for row in page["results"]]


def read_page(client, url):
    assert url is not None
    response = client.get(url)
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"next", "previous", "results"}
    assert len(body["results"]) <= 10
    return body


def traversed_ids(pages, reverse=False):
    return [
        row_id
        for page in (reversed(pages) if reverse else pages)
        for row_id in page_ids(page)
    ]


@pytest.mark.parametrize("placement", ["before", "same_time", "after"])
def test_new_snapshot_between_pages_respects_cursor_boundary(
    api_url, cursor_history, placement
):
    client, rows = cursor_history
    first = read_page(client, api_url("coin-history-list"))
    anchor = rows[9]
    timestamp = {
        "before": TIMESTAMP - timedelta(minutes=1),
        "same_time": anchor.snapshot.created_at,
        "after": rows[-1].snapshot.created_at + timedelta(minutes=1),
    }[placement]
    snapshot = Snapshot.objects.create(created_at=timestamp)
    added = [coin(snapshot, symbol=symbol) for symbol in ["BTC", "ETH", "SOL"]]
    ordered = sorted(rows + added, key=history_key)
    expected = [row.pk for row in ordered if history_key(row) > history_key(anchor)]

    remaining = collect_pages(client, first["next"])

    assert traversed_ids(remaining) == expected
    assert not set(page_ids(first)) & set(expected)
    previous = read_page(client, remaining[0]["previous"])
    assert (
        page_ids(previous)
        == [row.pk for row in ordered if history_key(row) <= history_key(anchor)][-10:]
    )


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("delete_snapshot", [False, True])
def test_cursor_does_not_require_anchor_row_or_snapshot(
    api_url, cursor_history, reverse, delete_snapshot
):
    client, rows = cursor_history
    pages = collect_pages(client, api_url("coin-history-list"))
    direction = "previous" if reverse else "next"
    anchor = rows[10 if reverse else 19]
    if delete_snapshot:
        removed = {row.pk for row in rows if row.snapshot_id == anchor.snapshot_id}
        Snapshot.objects.filter(pk=anchor.snapshot_id).delete()
    else:
        removed = {anchor.pk}
        CoinPrice.objects.filter(pk=anchor.pk).delete()
    expected = [
        row.pk
        for row in rows
        if row.pk not in removed
        and (
            history_key(row) < history_key(anchor)
            if reverse
            else history_key(row) > history_key(anchor)
        )
    ]

    remaining = collect_pages(client, pages[1][direction], direction)

    assert traversed_ids(remaining, reverse) == expected


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("remaining_count", [7, 25])
@pytest.mark.parametrize("delete_anchor", [False, True])
def test_empty_page_after_deletion_returns_to_all_surviving_boundary_rows(
    api_url, cursor_history, reverse, remaining_count, delete_anchor
):
    client, rows = cursor_history
    source = collect_pages(client, api_url("coin-history-list"))[2]
    anchor_index = 20 if reverse else 29
    surviving = (
        rows[anchor_index : anchor_index + remaining_count]
        if reverse
        else rows[anchor_index + 1 - remaining_count : anchor_index + 1]
    )
    if delete_anchor:
        surviving = [row for row in surviving if row.pk != rows[anchor_index].pk]
    surviving_ids = [row.pk for row in surviving]
    CoinPrice.objects.exclude(pk__in=surviving_ids).delete()
    direction = "previous" if reverse else "next"
    opposite = "next" if reverse else "previous"

    with CaptureQueriesContext(connection) as queries:
        empty = read_page(client, source[direction])
    assert len(queries) == 2
    assert empty["results"] == []
    assert empty[direction] is None
    recovered = read_page(client, empty[opposite])

    assert page_ids(recovered) == (
        surviving_ids[:10] if reverse else surviving_ids[-10:]
    )
    assert recovered[direction] is None
    query = parse_qs(urlsplit(empty[opposite]).query)
    if len(surviving_ids) <= 10:
        assert "cursor" not in query
    else:
        tokens = parse_qs(b64decode(query["cursor"][0]).decode())
        assert set(tokens) == ({"p", "r"} if reverse else {"p"})
        position = json.loads(tokens["p"][0])
        assert len(position) == 3 and isinstance(position[0], str)
        assert all(type(value) is int for value in position[1:])


@pytest.mark.parametrize("reverse", [False, True])
def test_old_cursor_after_all_rows_are_deleted_has_no_dangling_links(
    api_url, cursor_history, reverse
):
    client, _ = cursor_history
    source = collect_pages(client, api_url("coin-history-list"))[2]
    CoinPrice.objects.all().delete()

    empty = read_page(client, source["previous" if reverse else "next"])

    assert empty == {"next": None, "previous": None, "results": []}


def test_next_previous_after_partial_deletion_preserves_surviving_history(
    api_url,
    cursor_history,
):
    client, rows = cursor_history
    first = read_page(client, api_url("coin-history-list"))
    second = read_page(client, first["next"])
    removed = {rows[index].pk for index in [7, 8, 9, 10, 15, 18]}
    CoinPrice.objects.filter(pk__in=removed).delete()

    previous = read_page(client, second["previous"])
    remaining = collect_pages(client, previous["next"])

    assert page_ids(previous) == [row.pk for row in rows[:10] if row.pk not in removed]
    assert page_ids(previous) + traversed_ids(remaining) == [
        row.pk for row in rows if row.pk not in removed
    ]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "field,value",
    [
        ("symbol", "ETH"),
        ("min_price", "15"),
        ("max_price", "4.5"),
        ("search", "Ethereum"),
        ("symbol", "UNKNOWN"),
    ],
)
def test_old_cursor_applies_changed_filters_to_same_position(
    api_url, cursor_history, reverse, field, value
):
    client, rows = cursor_history
    original = collect_pages(client, api_url("coin-history-list"))[1]
    anchor = rows[10 if reverse else 19]
    direction = "previous" if reverse else "next"
    matches = {
        "symbol": lambda row: row.symbol == value,
        "search": lambda row: value.lower() in row.name.lower(),
        "min_price": lambda row: row.price >= float(value),
        "max_price": lambda row: row.price <= float(value),
    }[field]
    filtered = [row for row in rows if matches(row)]
    expected = [
        row.pk
        for row in filtered
        if (
            history_key(row) < history_key(anchor)
            if reverse
            else history_key(row) > history_key(anchor)
        )
    ]
    url = replace_query_param(original[direction], field, value)

    pages = collect_pages(client, url, direction)

    assert traversed_ids(pages, reverse) == expected
    if not filtered:
        assert pages[0] == {"next": None, "previous": None, "results": []}
    elif not expected:
        opposite = "next" if reverse else "previous"
        recovered = read_page(client, pages[0][opposite])
        filtered_ids = [row.pk for row in filtered]
        assert page_ids(recovered) == (
            filtered_ids[:10] if reverse else filtered_ids[-10:]
        )


def test_old_cursor_does_not_bypass_validation_of_changed_filters(
    api_url, cursor_history
):
    client, _ = cursor_history
    first = read_page(client, api_url("coin-history-list"))

    response = client.get(replace_query_param(first["next"], "min_price", "NaN"))

    assert response.status_code == 400
    assert response.json() == {
        "error": "min_price: Введите конечное число.",
        "code": "validation_error",
    }


@pytest.mark.parametrize("reverse", [False, True])
def test_old_filtered_cursor_accepts_replaced_symbol_bounds_and_search(
    api_url, cursor_history, reverse
):
    client, rows = cursor_history
    original = collect_pages(
        client,
        api_url("coin-history-list")
        + "?symbol=BTC&min_price=0&max_price=20&search=Bitcoin",
    )[1]
    anchor = rows[20 if reverse else 38]
    direction = "previous" if reverse else "next"
    url = original[direction]
    for field, value in {
        "symbol": "ETH",
        "min_price": "2",
        "max_price": "25",
        "search": "Ethereum",
    }.items():
        url = replace_query_param(url, field, value)
    expected = [
        row.pk
        for row in rows
        if row.symbol == "ETH"
        and 2 <= row.price <= 25
        and (
            history_key(row) < history_key(anchor)
            if reverse
            else history_key(row) > history_key(anchor)
        )
    ]

    pages = collect_pages(client, url, direction)

    assert traversed_ids(pages, reverse) == expected
