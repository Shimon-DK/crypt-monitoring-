from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from crypto.models import Balance, CoinPrice, Portfolio, Snapshot
from crypto.portfolio_service import (
    BalanceNotInitializedError,
    PortfolioService,
)

pytestmark = pytest.mark.django_db(transaction=True)
BASE_TIME = datetime(2026, 11, 4, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
def require_postgresql():
    assert connection.vendor == "postgresql"


@pytest.fixture
def user(django_user_model):
    return django_user_model.objects.create_user(username="portfolio_query_user")


@pytest.fixture
def other_user(django_user_model):
    return django_user_model.objects.create_user(username="portfolio_query_other_user")


def add_price(
    snapshot: Snapshot,
    *,
    symbol: str = "BTC",
    price: float = 10,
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
    amount: Decimal = Decimal("2"),
    buy_price: Decimal = Decimal("8"),
) -> Portfolio:
    return Portfolio.objects.create(
        user=user,
        symbol=symbol,
        amount=amount,
        buy_price=buy_price,
    )


def test_list_positions_returns_only_the_requested_users_positions(user, other_user):
    own = add_position(user)
    add_position(other_user)

    page = PortfolioService.list_positions(user=user, limit=20, offset=0)

    assert page["count"] == 1
    assert [position["id"] for position in page["results"]] == [own.pk]


def test_latest_snapshot_uses_created_at_then_id_and_matches_symbol_case(user):
    position = add_position(user, symbol="BTC")
    older = Snapshot.objects.create(created_at=BASE_TIME)
    latest = Snapshot.objects.create(created_at=BASE_TIME + timedelta(minutes=1))
    latest_tie = Snapshot.objects.create(created_at=latest.created_at)
    add_price(older, symbol="BTC", price=3)
    add_price(latest, symbol="BTC", price=4)
    add_price(latest_tie, symbol="btc", price=5)

    page = PortfolioService.list_positions(user=user, limit=20, offset=0)

    assert page["results"][0]["id"] == position.pk
    assert page["results"][0]["current_price"] == Decimal("5.000000000000")


def test_multiple_positions_for_same_symbol_are_kept_and_valued(user):
    first = add_position(user, amount=Decimal("1"))
    second = add_position(user, amount=Decimal("3"), buy_price=Decimal("9"))
    snapshot = Snapshot.objects.create()
    add_price(snapshot, price=7)

    page = PortfolioService.list_positions(user=user, limit=20, offset=0)

    assert page["count"] == 2
    assert [position["id"] for position in page["results"]] == [
        first.pk,
        second.pk,
    ]
    assert [position["current_value"] for position in page["results"]] == [
        Decimal("7.000000000000"),
        Decimal("21.000000000000"),
    ]


def test_positions_without_a_price_remain_in_results(user):
    position = add_position(user)

    page = PortfolioService.list_positions(user=user, limit=20, offset=0)

    assert page["count"] == 1
    assert page["results"][0] == {
        "id": position.pk,
        "symbol": "BTC",
        "amount": Decimal("2"),
        "buy_price": Decimal("8"),
        "bought_at": position.bought_at,
        "current_price": None,
        "current_value": None,
        "unrealized_profit_loss": None,
    }


@pytest.mark.parametrize("invalid_price", [0.0, float("nan"), float("inf")])
def test_invalid_market_price_is_reported_as_unpriced(user, invalid_price):
    add_position(user)
    snapshot = Snapshot.objects.create()
    add_price(snapshot, price=invalid_price)

    position = PortfolioService.list_positions(user=user, limit=20, offset=0)[
        "results"
    ][0]

    assert position["current_price"] is None
    assert position["current_value"] is None
    assert position["unrealized_profit_loss"] is None


def test_latest_snapshot_without_symbol_does_not_fall_back_to_older_price(user):
    add_position(user)
    older = Snapshot.objects.create(created_at=BASE_TIME)
    Snapshot.objects.create(created_at=BASE_TIME + timedelta(days=1))
    add_price(older, price=12)

    position = PortfolioService.list_positions(user=user, limit=20, offset=0)[
        "results"
    ][0]

    assert position["current_price"] is None


def test_no_snapshots_keeps_positions_without_current_value(user):
    add_position(user)

    position = PortfolioService.list_positions(user=user, limit=20, offset=0)[
        "results"
    ][0]

    assert position["current_price"] is None
    assert position["current_value"] is None


def test_position_value_and_profit_loss_keep_full_decimal_precision(user):
    amount = Decimal("0.123456789012345678")
    buy_price = Decimal("1.234567890123")
    position = add_position(user, amount=amount, buy_price=buy_price)
    snapshot = Snapshot.objects.create()
    add_price(snapshot, price=1.2345678901235)

    result = PortfolioService.list_positions(user=user, limit=20, offset=0)["results"][
        0
    ]
    current_price = Decimal("1.234567890124")
    with localcontext() as context:
        context.prec = 70
        current_value = amount * current_price
        expected_profit_loss = current_value - amount * buy_price

    assert result["id"] == position.pk
    assert result["current_price"] == current_price
    assert result["current_value"] == current_value
    assert result["unrealized_profit_loss"] == expected_profit_loss


def test_valuation_price_matches_buy_sell_price_normalization(user):
    Balance.objects.create(user=user, amount=Decimal("100"))
    snapshot = Snapshot.objects.create()
    raw_price = 1.2345678901235
    add_price(snapshot, price=raw_price)

    purchase = PortfolioService.buy(user=user, symbol="BTC", amount=Decimal("1"))
    result = PortfolioService.list_positions(user=user, limit=20, offset=0)
    sale = PortfolioService.sell(
        user=user,
        position_id=purchase["position"].pk,
        amount=Decimal("1"),
    )

    expected_price = Decimal(str(raw_price)).quantize(
        Decimal("0.000000000001"),
        rounding=ROUND_HALF_UP,
    )
    assert result["results"][0]["current_price"] == purchase["price"] == expected_price
    assert sale["price"] == expected_price


def test_server_side_pagination_is_stable_and_returns_total_count(user):
    positions = [add_position(user, symbol=f"C{index}") for index in range(5)]

    with CaptureQueriesContext(connection) as queries:
        page = PortfolioService.list_positions(user=user, limit=2, offset=2)

    select_queries = [
        query["sql"] for query in queries if query["sql"].lstrip().startswith("SELECT")
    ]
    assert page["count"] == 5
    assert [position["id"] for position in page["results"]] == [
        positions[2].pk,
        positions[3].pk,
    ]
    assert len(select_queries) == 2
    page_sql = select_queries[1].upper()
    assert "ORDER BY PORTFOLIO.ID" in page_sql
    assert "LIMIT 2 OFFSET 2" in page_sql


def test_list_positions_uses_a_fixed_number_of_queries(user):
    snapshot = Snapshot.objects.create()
    add_price(snapshot)
    for _ in range(8):
        add_position(user)

    with CaptureQueriesContext(connection) as queries:
        page = PortfolioService.list_positions(user=user, limit=3, offset=0)

    assert page["count"] == 8
    assert (
        len([query for query in queries if query["sql"].lstrip().startswith("SELECT")])
        == 2
    )


def test_summary_aggregates_the_entire_portfolio_independent_of_page(user):
    Balance.objects.create(user=user, amount=Decimal("11"))
    first = add_position(user, amount=Decimal("2"), buy_price=Decimal("3"))
    second = add_position(user, amount=Decimal("4"), buy_price=Decimal("5"))
    snapshot = Snapshot.objects.create()
    add_price(snapshot, price=7)

    first_page = PortfolioService.list_positions(user=user, limit=1, offset=0)
    summary = PortfolioService.summary(user=user)

    assert first_page["count"] == 2
    assert len(first_page["results"]) == 1
    assert summary == {
        "cash_balance": Decimal("11"),
        "cost_basis": Decimal("26"),
        "holdings_value": Decimal("42"),
        "total_value": Decimal("53"),
        "unrealized_profit_loss": Decimal("16"),
        "unpriced_positions": 0,
    }
    assert first.pk != second.pk


def test_empty_portfolio_summary_uses_zero_values(user):
    Balance.objects.create(user=user, amount=Decimal("12.345"))

    assert PortfolioService.summary(user=user) == {
        "cash_balance": Decimal("12.345"),
        "cost_basis": Decimal("0"),
        "holdings_value": Decimal("0"),
        "total_value": Decimal("12.345"),
        "unrealized_profit_loss": Decimal("0"),
        "unpriced_positions": 0,
    }


def test_summary_requires_an_initialized_balance(user):
    with pytest.raises(BalanceNotInitializedError):
        PortfolioService.summary(user=user)


def test_summary_values_are_unknown_when_any_position_is_unpriced(user):
    Balance.objects.create(user=user, amount=Decimal("10"))
    add_position(user, symbol="BTC")
    add_position(user, symbol="ETH")
    snapshot = Snapshot.objects.create()
    add_price(snapshot, symbol="BTC", price=10)

    assert PortfolioService.summary(user=user) == {
        "cash_balance": Decimal("10"),
        "cost_basis": Decimal("32"),
        "holdings_value": None,
        "total_value": None,
        "unrealized_profit_loss": None,
        "unpriced_positions": 1,
    }
