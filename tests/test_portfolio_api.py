from base64 import b64encode
from decimal import Decimal

import pytest
from django.urls import reverse
from rest_framework.test import APIClient
from rest_framework.throttling import SimpleRateThrottle
from rest_framework_simplejwt.tokens import RefreshToken

from crypto.models import Balance, CoinPrice, Portfolio, Snapshot

pytestmark = pytest.mark.django_db


@pytest.fixture
def user(django_user_model):
    return django_user_model.objects.create_user(username="portfolio_api_user")


@pytest.fixture
def other_user(django_user_model):
    return django_user_model.objects.create_user(username="portfolio_api_other")


@pytest.fixture
def api_client():
    return APIClient()


@pytest.fixture
def authenticated_client(api_client, user):
    access = RefreshToken.for_user(user).access_token
    api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
    return api_client


def api_url(name: str) -> str:
    return reverse(name, kwargs={"version": "v1"})


def add_price(
    snapshot: Snapshot, *, symbol: str = "BTC", price: float = 10
) -> CoinPrice:
    return CoinPrice.objects.create(
        snapshot=snapshot,
        name=symbol,
        symbol=symbol,
        price=price,
        change_24h=0,
        total_volume=0,
        market_cap=0,
    )


def add_position(
    user,
    *,
    symbol: str = "BTC",
    amount: Decimal = Decimal("1"),
    buy_price: Decimal = Decimal("8"),
) -> Portfolio:
    return Portfolio.objects.create(
        user=user,
        symbol=symbol,
        amount=amount,
        buy_price=buy_price,
    )


@pytest.mark.parametrize(
    "method,route,data",
    [
        ("get", "portfolio-list", None),
        ("post", "portfolio-buy", {"symbol": "BTC", "amount": "1"}),
        ("post", "portfolio-sell", {"position_id": 1, "amount": "1"}),
        ("get", "portfolio-summary", None),
    ],
)
def test_all_portfolio_endpoints_require_jwt(api_client, method, route, data):
    response = getattr(api_client, method)(api_url(route), data, format="json")

    assert response.status_code == 401
    assert response["WWW-Authenticate"].startswith("Bearer")
    assert set(response.json()) == {"error", "code"}


@pytest.mark.parametrize("auth_type", ["session", "basic"])
def test_portfolio_rejects_non_jwt_authentication(
    api_client, user, auth_type, monkeypatch
):
    if auth_type == "session":
        api_client.force_login(user)
    else:
        user.set_password("ТестовыйПароль42!")
        user.save(update_fields=["password"])
        credentials = b64encode(f"{user.username}:ТестовыйПароль42!".encode()).decode()
        api_client.credentials(HTTP_AUTHORIZATION=f"Basic {credentials}")

    response = api_client.get(api_url("portfolio-list"))

    assert response.status_code == 401


def test_buy_creates_owned_position_and_serializes_exact_decimal_strings(
    authenticated_client, user, other_user
):
    Balance.objects.create(user=user, amount=Decimal("0.1"))
    snapshot = Snapshot.objects.create()
    add_price(snapshot, price=0.012)

    response = authenticated_client.post(
        api_url("portfolio-buy") + f"?user={other_user.pk}",
        {"symbol": " btc ", "amount": "1", "user": other_user.pk},
        format="json",
    )

    assert response.status_code == 201
    body = response.json()
    position = Portfolio.objects.get()
    assert position.user == user
    assert position.symbol == "BTC"
    assert body == {
        "position": {
            "id": position.pk,
            "symbol": "BTC",
            "amount": "1.000000000000000000",
            "buy_price": "0.012000000000",
            "bought_at": position.bought_at.isoformat().replace("+00:00", "Z"),
        },
        "price": "0.012000000000",
        "spent": "0.012000000000000000000000000000",
        "balance": "0.088000000000000000000000000000",
    }
    assert all(isinstance(body[field], str) for field in ("price", "spent", "balance"))


def test_insufficient_balance_returns_conflict_without_changes(
    authenticated_client, user
):
    balance = Balance.objects.create(user=user, amount=Decimal("0.01"))
    snapshot = Snapshot.objects.create()
    add_price(snapshot, price=0.012)

    response = authenticated_client.post(
        api_url("portfolio-buy"),
        {"symbol": "BTC", "amount": "1"},
        format="json",
    )

    assert response.status_code == 409
    assert response.json()["code"] == "insufficient_balance"
    balance.refresh_from_db()
    assert balance.amount == Decimal("0.01")
    assert not Portfolio.objects.exists()


def test_buy_without_balance_returns_conflict(authenticated_client, user):
    snapshot = Snapshot.objects.create()
    add_price(snapshot)

    response = authenticated_client.post(
        api_url("portfolio-buy"),
        {"symbol": "BTC", "amount": "1"},
        format="json",
    )

    assert response.status_code == 409
    assert response.json()["code"] == "balance_not_initialized"
    assert not Portfolio.objects.exists()


@pytest.mark.parametrize(
    "symbol,price",
    [("BTC", None), ("BTC", 0.0), ("BTC", float("nan"))],
)
def test_buy_without_executable_latest_price_returns_conflict(
    authenticated_client, user, symbol, price
):
    Balance.objects.create(user=user, amount=Decimal("100"))
    if price is not None:
        snapshot = Snapshot.objects.create()
        add_price(snapshot, symbol=symbol, price=price)

    response = authenticated_client.post(
        api_url("portfolio-buy"),
        {"symbol": symbol, "amount": "1"},
        format="json",
    )

    assert response.status_code == 409
    assert response.json()["code"] == "market_price_unavailable"
    assert Balance.objects.get(user=user).amount == Decimal("100")
    assert not Portfolio.objects.exists()


def test_partial_and_full_sale_return_exact_contract(authenticated_client, user):
    balance = Balance.objects.create(user=user, amount=Decimal("0"))
    position = add_position(
        user,
        amount=Decimal("1"),
        buy_price=Decimal("0.010000000000"),
    )
    snapshot = Snapshot.objects.create()
    add_price(snapshot, price=0.012)

    partial = authenticated_client.post(
        api_url("portfolio-sell"),
        {"position_id": position.pk, "amount": "0.5"},
        format="json",
    )

    assert partial.status_code == 200
    assert partial.json() == {
        "position_id": position.pk,
        "amount_sold": "0.500000000000000000",
        "price": "0.012000000000",
        "proceeds": "0.006000000000000000000000000000",
        "remaining_amount": "0.500000000000000000",
        "balance": "0.006000000000000000000000000000",
    }

    full = authenticated_client.post(
        api_url("portfolio-sell"),
        {"position_id": position.pk, "amount": "0.5"},
        format="json",
    )

    assert full.status_code == 200
    assert full.json()["remaining_amount"] is None
    assert full.json()["balance"] == "0.012000000000000000000000000000"
    assert not Portfolio.objects.filter(pk=position.pk).exists()
    balance.refresh_from_db()
    assert balance.amount == Decimal("0.012")


def test_foreign_and_missing_positions_are_not_disclosed_when_balance_exists(
    authenticated_client, user, other_user
):
    Balance.objects.create(user=user, amount=Decimal("0"))
    foreign = add_position(other_user)
    snapshot = Snapshot.objects.create()
    add_price(snapshot)

    foreign_response = authenticated_client.post(
        api_url("portfolio-sell"),
        {"position_id": foreign.pk, "amount": "1"},
        format="json",
    )
    missing_response = authenticated_client.post(
        api_url("portfolio-sell"),
        {"position_id": foreign.pk + 100, "amount": "1"},
        format="json",
    )

    assert foreign_response.status_code == missing_response.status_code == 404
    assert foreign_response.json() == missing_response.json()
    assert foreign_response.json()["code"] == "portfolio_position_not_found"
    assert Portfolio.objects.filter(pk=foreign.pk, user=other_user).exists()


def test_sale_above_available_quantity_returns_conflict_without_changes(
    authenticated_client, user
):
    balance = Balance.objects.create(user=user, amount=Decimal("0"))
    position = add_position(user, amount=Decimal("0.5"))
    snapshot = Snapshot.objects.create()
    add_price(snapshot)

    response = authenticated_client.post(
        api_url("portfolio-sell"),
        {"position_id": position.pk, "amount": "1"},
        format="json",
    )

    assert response.status_code == 409
    assert response.json()["code"] == "insufficient_position_amount"
    position.refresh_from_db()
    balance.refresh_from_db()
    assert position.amount == Decimal("0.5")
    assert balance.amount == Decimal("0")


def test_balance_overflow_returns_conflict_without_partial_sale(
    authenticated_client, user
):
    balance = Balance.objects.create(
        user=user,
        amount=Decimal("999999999999999999999999999999.999999999999999999999999999999"),
    )
    position = add_position(user, amount=Decimal("1"), buy_price=Decimal("1"))
    snapshot = Snapshot.objects.create()
    add_price(snapshot, price=1)

    response = authenticated_client.post(
        api_url("portfolio-sell"),
        {"position_id": position.pk, "amount": "1"},
        format="json",
    )

    assert response.status_code == 409
    assert response.json()["code"] == "balance_amount_overflow"
    balance.refresh_from_db()
    position.refresh_from_db()
    assert balance.amount == Decimal(
        "999999999999999999999999999999.999999999999999999999999999999"
    )
    assert position.amount == Decimal("1")


@pytest.mark.parametrize("route", ["portfolio-sell", "portfolio-summary"])
def test_balance_must_be_initialized_for_sell_and_summary(authenticated_client, route):
    response = (
        authenticated_client.get(api_url(route))
        if route == "portfolio-summary"
        else authenticated_client.post(
            api_url(route), {"position_id": 1, "amount": "1"}, format="json"
        )
    )

    assert response.status_code == 409
    assert response.json()["code"] == "balance_not_initialized"


@pytest.mark.parametrize(
    "route,data",
    [
        ("portfolio-buy", {}),
        ("portfolio-buy", {"symbol": "BTC"}),
        ("portfolio-buy", {"symbol": "", "amount": "1"}),
        ("portfolio-buy", {"symbol": 123, "amount": "1"}),
        ("portfolio-buy", {"symbol": "X" * 21, "amount": "1"}),
        ("portfolio-buy", {"symbol": "BTC", "amount": "0"}),
        ("portfolio-buy", {"symbol": "BTC", "amount": "-1"}),
        ("portfolio-buy", {"symbol": "BTC", "amount": "0.0000000000000000001"}),
        ("portfolio-sell", {"position_id": True, "amount": "1"}),
        ("portfolio-sell", {"position_id": 0, "amount": "1"}),
        ("portfolio-sell", {"position_id": "invalid", "amount": "1"}),
        ("portfolio-sell", {"position_id": 1, "amount": "0"}),
    ],
)
def test_invalid_requests_use_standard_validation_error(
    authenticated_client, route, data
):
    response = authenticated_client.post(api_url(route), data, format="json")

    assert response.status_code == 400
    assert response.json()["code"] == "validation_error"
    assert set(response.json()) == {"error", "code"}


def test_list_is_paginated_isolated_and_keeps_unpriced_positions(
    authenticated_client, user, other_user
):
    own = [add_position(user, symbol=f"C{index}") for index in range(12)]
    add_position(other_user, symbol="OTHER")

    first = authenticated_client.get(api_url("portfolio-list"))

    assert first.status_code == 200
    body = first.json()
    assert set(body) == {"count", "next", "previous", "results"}
    assert body["count"] == 12
    assert len(body["results"]) == 10
    assert body["previous"] is None
    assert body["next"] is not None
    assert [item["id"] for item in body["results"]] == [item.pk for item in own[:10]]
    assert body["results"][0]["current_price"] is None
    assert body["results"][0]["current_value"] is None

    second = authenticated_client.get(body["next"])

    assert second.status_code == 200
    assert second.json()["count"] == 12
    assert [item["id"] for item in second.json()["results"]] == [
        item.pk for item in own[10:]
    ]


def test_page_last_and_invalid_page_follow_drf_behavior(authenticated_client, user):
    positions = [add_position(user, symbol=f"C{index}") for index in range(12)]

    last = authenticated_client.get(api_url("portfolio-list") + "?page=last")
    invalid = authenticated_client.get(api_url("portfolio-list") + "?page=3")

    assert last.status_code == 200
    assert [item["id"] for item in last.json()["results"]] == [
        item.pk for item in positions[10:]
    ]
    assert invalid.status_code == 404
    assert invalid.json()["code"] == "not_found"


def test_extremely_large_page_number_returns_not_found(authenticated_client, user):
    add_position(user)

    response = authenticated_client.get(
        api_url("portfolio-list") + "?page=100000000000000000000"
    )

    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


def test_empty_portfolio_list_returns_standard_empty_page(authenticated_client):
    response = authenticated_client.get(api_url("portfolio-list"))

    assert response.status_code == 200
    assert response.json() == {
        "count": 0,
        "next": None,
        "previous": None,
        "results": [],
    }


def test_summary_uses_entire_portfolio_and_returns_decimal_strings(
    authenticated_client, user
):
    Balance.objects.create(user=user, amount=Decimal("10"))
    add_position(user, symbol="BTC", amount=Decimal("2"), buy_price=Decimal("3"))
    add_position(user, symbol="ETH", amount=Decimal("4"), buy_price=Decimal("5"))
    snapshot = Snapshot.objects.create()
    add_price(snapshot, symbol="BTC", price=7)
    add_price(snapshot, symbol="ETH", price=8)

    response = authenticated_client.get(api_url("portfolio-summary"))

    assert response.status_code == 200
    assert response.json() == {
        "cash_balance": "10.000000000000000000000000000000",
        "cost_basis": "26.000000000000000000000000000000",
        "holdings_value": "46.000000000000000000000000000000",
        "total_value": "56.000000000000000000000000000000",
        "unrealized_profit_loss": "20.000000000000000000000000000000",
        "unpriced_positions": 0,
    }


def test_summary_serializes_totals_larger_than_thirty_integer_digits(
    authenticated_client, user
):
    Balance.objects.create(user=user, amount=Decimal("0"))
    for _ in range(2):
        add_position(
            user,
            amount=Decimal("999999999999"),
            buy_price=Decimal("1"),
        )
    snapshot = Snapshot.objects.create()
    add_price(snapshot, price=900000000000000000.0)

    response = authenticated_client.get(api_url("portfolio-summary"))

    assert response.status_code == 200
    body = response.json()
    expected_holdings = Decimal("1799999999998200000000000000000")
    expected_profit_loss = Decimal("1799999999998199998000000000002")
    assert Decimal(body["cost_basis"]) == Decimal("1999999999998")
    assert Decimal(body["holdings_value"]) == expected_holdings
    assert Decimal(body["total_value"]) == expected_holdings
    assert Decimal(body["unrealized_profit_loss"]) == expected_profit_loss
    assert all(
        isinstance(body[field], str)
        for field in (
            "cash_balance",
            "cost_basis",
            "holdings_value",
            "total_value",
            "unrealized_profit_loss",
        )
    )


def test_empty_portfolio_summary_returns_cash_and_zero_values(
    authenticated_client, user
):
    Balance.objects.create(user=user, amount=Decimal("12.345"))

    response = authenticated_client.get(api_url("portfolio-summary"))

    assert response.status_code == 200
    assert response.json() == {
        "cash_balance": "12.345000000000000000000000000000",
        "cost_basis": "0.000000000000000000000000000000",
        "holdings_value": "0.000000000000000000000000000000",
        "total_value": "12.345000000000000000000000000000",
        "unrealized_profit_loss": "0.000000000000000000000000000000",
        "unpriced_positions": 0,
    }


def test_summary_nullable_values_when_any_position_is_unpriced(
    authenticated_client, user
):
    Balance.objects.create(user=user, amount=Decimal("10"))
    add_position(user, symbol="BTC")
    add_position(user, symbol="ETH")
    snapshot = Snapshot.objects.create()
    add_price(snapshot, symbol="BTC", price=10)

    response = authenticated_client.get(api_url("portfolio-summary"))

    assert response.status_code == 200
    assert response.json() == {
        "cash_balance": "10.000000000000000000000000000000",
        "cost_basis": "16.000000000000000000000000000000",
        "holdings_value": None,
        "total_value": None,
        "unrealized_profit_loss": None,
        "unpriced_positions": 1,
    }


def test_portfolio_throttling_uses_the_project_user_rate(
    authenticated_client, monkeypatch
):
    now = [1_000_000.0]
    monkeypatch.setattr(SimpleRateThrottle, "timer", staticmethod(lambda: now[0]))

    for _ in range(100):
        assert authenticated_client.get(api_url("portfolio-list")).status_code == 200

    response = authenticated_client.get(api_url("portfolio-list"))

    assert response.status_code == 429
    assert response.json()["code"] == "throttled"
    assert "Retry-After" in response
