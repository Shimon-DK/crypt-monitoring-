from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Event, local
from time import monotonic

import pytest
from django.db import connection, connections

from crypto import portfolio_service
from crypto.models import Balance, CoinPrice, Portfolio, Snapshot
from crypto.portfolio_service import (
    BalanceAmountOverflowError,
    BalanceNotInitializedError,
    InsufficientBalanceError,
    InsufficientPositionAmountError,
    InvalidMarketPriceError,
    InvalidPortfolioInputError,
    MarketPriceNotFoundError,
    PortfolioPositionNotFoundError,
    PortfolioService,
)

pytestmark = pytest.mark.django_db(transaction=True)
BASE_TIME = datetime(2026, 11, 4, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
def require_postgresql():
    assert connection.vendor == "postgresql"


@pytest.fixture
def user(django_user_model):
    return django_user_model.objects.create_user(username="portfolio_service_user")


@pytest.fixture
def other_user(django_user_model):
    return django_user_model.objects.create_user(
        username="portfolio_service_other_user"
    )


@pytest.fixture
def balance(user):
    return Balance.objects.create(user=user, amount=Decimal("100"))


def add_price(
    snapshot: Snapshot, *, symbol: str = "BTC", price: float = 10
) -> CoinPrice:
    return CoinPrice.objects.create(
        snapshot=snapshot,
        name="Bitcoin",
        symbol=symbol,
        price=price,
        change_24h=0,
        total_volume=1,
        market_cap=1,
    )


def add_snapshot(
    *,
    price: float | None = 10,
    symbol: str = "BTC",
    created_at: datetime = BASE_TIME,
) -> Snapshot:
    snapshot = Snapshot.objects.create(created_at=created_at)
    if price is not None:
        add_price(snapshot, symbol=symbol, price=price)
    return snapshot


def test_buy_creates_position_and_debits_exact_amount(user, balance):
    add_snapshot(price=10.1234567890125)

    result = PortfolioService.buy(user=user, symbol=" btc ", amount=Decimal("2.5"))

    assert result["position"].user == user
    assert result["position"].symbol == "BTC"
    assert result["position"].amount == Decimal("2.5")
    assert result["position"].buy_price == Decimal("10.123456789013")
    assert result["price"] == Decimal("10.123456789013")
    assert result["spent"] == Decimal("25.3086419725325")
    assert result["balance"] == Decimal("74.6913580274675")
    balance.refresh_from_db()
    assert balance.amount == result["balance"]


def test_insufficient_balance_raises_value_error_without_changes(user, balance):
    add_snapshot(price=3)
    balance.amount = Decimal("1")
    balance.save(update_fields=["amount"])

    with pytest.raises(InsufficientBalanceError) as error:
        PortfolioService.buy(user=user, symbol="BTC", amount=Decimal("1"))

    assert isinstance(error.value, ValueError)
    balance.refresh_from_db()
    assert balance.amount == Decimal("1")
    assert not Portfolio.objects.filter(user=user).exists()


def test_repeated_buy_creates_separate_positions(user, balance):
    add_snapshot(price=2)

    first = PortfolioService.buy(user=user, symbol="BTC", amount=Decimal("1"))
    second = PortfolioService.buy(user=user, symbol="btc", amount=Decimal("1"))

    assert first["position"].pk != second["position"].pk
    assert Portfolio.objects.filter(user=user, symbol="BTC").count() == 2
    balance.refresh_from_db()
    assert balance.amount == Decimal("96")


def test_partial_sale_credits_balance_and_keeps_remainder(user):
    balance = Balance.objects.create(user=user, amount=Decimal("0"))
    add_snapshot(price=12.5)
    position = Portfolio.objects.create(
        user=user,
        symbol="BTC",
        amount=Decimal("1.25"),
        buy_price=Decimal("8"),
    )

    result = PortfolioService.sell(
        user=user,
        position_id=position.pk,
        amount=Decimal("0.5"),
    )

    position.refresh_from_db()
    balance.refresh_from_db()
    assert result["position_id"] == position.pk
    assert result["amount_sold"] == Decimal("0.5")
    assert result["price"] == Decimal("12.5")
    assert result["proceeds"] == Decimal("6.25")
    assert result["remaining_amount"] == position.amount == Decimal("0.75")
    assert result["balance"] == balance.amount == Decimal("6.25")


def test_full_sale_deletes_position_and_returns_no_remainder(user):
    balance = Balance.objects.create(user=user, amount=Decimal("0"))
    add_snapshot(price=12)
    position = Portfolio.objects.create(
        user=user,
        symbol="BTC",
        amount=Decimal("0.75"),
        buy_price=Decimal("10"),
    )

    result = PortfolioService.sell(
        user=user,
        position_id=position.pk,
        amount=Decimal("0.75"),
    )

    assert result["remaining_amount"] is None
    assert not Portfolio.objects.filter(pk=position.pk).exists()
    balance.refresh_from_db()
    assert result["balance"] == balance.amount == Decimal("9")


def test_sale_over_available_amount_does_not_change_position_or_balance(user):
    balance = Balance.objects.create(user=user, amount=Decimal("3"))
    add_snapshot(price=10)
    position = Portfolio.objects.create(
        user=user,
        symbol="BTC",
        amount=Decimal("0.5"),
        buy_price=Decimal("8"),
    )

    with pytest.raises(InsufficientPositionAmountError):
        PortfolioService.sell(
            user=user,
            position_id=position.pk,
            amount=Decimal("0.500000000000000001"),
        )

    position.refresh_from_db()
    balance.refresh_from_db()
    assert position.amount == Decimal("0.5")
    assert balance.amount == Decimal("3")


def test_user_cannot_sell_another_users_position(user, other_user):
    balance = Balance.objects.create(user=user, amount=Decimal("4"))
    other_balance = Balance.objects.create(user=other_user, amount=Decimal("2"))
    add_snapshot(price=10)
    foreign_position = Portfolio.objects.create(
        user=other_user,
        symbol="BTC",
        amount=Decimal("1"),
        buy_price=Decimal("8"),
    )

    with pytest.raises(PortfolioPositionNotFoundError):
        PortfolioService.sell(
            user=user,
            position_id=foreign_position.pk,
            amount=Decimal("0.5"),
        )

    balance.refresh_from_db()
    other_balance.refresh_from_db()
    foreign_position.refresh_from_db()
    assert balance.amount == Decimal("4")
    assert other_balance.amount == Decimal("2")
    assert foreign_position.amount == Decimal("1")


def test_missing_balance_is_not_created_for_buy_or_sell(user):
    add_snapshot(price=10)
    position = Portfolio.objects.create(
        user=user,
        symbol="BTC",
        amount=Decimal("1"),
        buy_price=Decimal("8"),
    )

    with pytest.raises(BalanceNotInitializedError):
        PortfolioService.buy(user=user, symbol="BTC", amount=Decimal("1"))
    with pytest.raises(BalanceNotInitializedError):
        PortfolioService.sell(
            user=user,
            position_id=position.pk,
            amount=Decimal("0.5"),
        )

    assert not Balance.objects.filter(user=user).exists()
    position.refresh_from_db()
    assert position.amount == Decimal("1")


def test_missing_snapshot_price_is_an_error_and_does_not_change_balance(user, balance):
    with pytest.raises(MarketPriceNotFoundError):
        PortfolioService.buy(user=user, symbol="BTC", amount=Decimal("1"))

    balance.refresh_from_db()
    assert balance.amount == Decimal("100")
    assert not Portfolio.objects.filter(user=user).exists()


def test_price_missing_from_latest_snapshot_does_not_fall_back_to_older_snapshot(
    user, balance
):
    add_snapshot(price=10, created_at=BASE_TIME - timedelta(days=1))
    add_snapshot(price=None, created_at=BASE_TIME)

    with pytest.raises(MarketPriceNotFoundError):
        PortfolioService.buy(user=user, symbol="BTC", amount=Decimal("1"))

    balance.refresh_from_db()
    assert balance.amount == Decimal("100")


def test_zero_market_price_is_rejected(user, balance):
    add_snapshot(price=0)

    with pytest.raises(InvalidMarketPriceError):
        PortfolioService.buy(user=user, symbol="BTC", amount=Decimal("1"))

    balance.refresh_from_db()
    assert balance.amount == Decimal("100")
    assert not Portfolio.objects.filter(user=user).exists()


def test_sale_without_a_valid_latest_price_preserves_position_and_balance(user):
    balance = Balance.objects.create(user=user, amount=Decimal("4"))
    position = Portfolio.objects.create(
        user=user,
        symbol="BTC",
        amount=Decimal("1"),
        buy_price=Decimal("8"),
    )

    with pytest.raises(MarketPriceNotFoundError):
        PortfolioService.sell(
            user=user,
            position_id=position.pk,
            amount=Decimal("0.5"),
        )

    balance.refresh_from_db()
    position.refresh_from_db()
    assert balance.amount == Decimal("4")
    assert position.amount == Decimal("1")


def test_sale_that_would_overflow_balance_is_rejected_without_changes(user):
    balance = Balance.objects.create(
        user=user,
        amount=Decimal("999999999999999999999999999999.999999999999999999999999999999"),
    )
    add_snapshot(price=1)
    position = Portfolio.objects.create(
        user=user,
        symbol="BTC",
        amount=Decimal("1"),
        buy_price=Decimal("1"),
    )

    with pytest.raises(BalanceAmountOverflowError):
        PortfolioService.sell(
            user=user,
            position_id=position.pk,
            amount=Decimal("1"),
        )

    balance.refresh_from_db()
    position.refresh_from_db()
    assert balance.amount == Decimal(
        "999999999999999999999999999999.999999999999999999999999999999"
    )
    assert position.amount == Decimal("1")


def test_latest_snapshot_uses_created_at_then_id_and_matches_symbol_case(user, balance):
    add_snapshot(price=1, created_at=BASE_TIME - timedelta(days=1))
    add_snapshot(price=2, symbol="BtC", created_at=BASE_TIME)
    add_snapshot(price=3, symbol="bTc", created_at=BASE_TIME)

    result = PortfolioService.buy(user=user, symbol=" btc ", amount=Decimal("1"))

    assert result["price"] == Decimal("3")
    assert result["position"].symbol == "BTC"
    balance.refresh_from_db()
    assert balance.amount == Decimal("97")


def test_split_sales_do_not_create_money_from_rounding(user):
    balance = Balance.objects.create(user=user, amount=Decimal("0.012"))
    add_snapshot(price=0.012)
    purchase = PortfolioService.buy(
        user=user,
        symbol="BTC",
        amount=Decimal("1"),
    )

    first = PortfolioService.sell(
        user=user,
        position_id=purchase["position"].pk,
        amount=Decimal("0.5"),
    )
    second = PortfolioService.sell(
        user=user,
        position_id=purchase["position"].pk,
        amount=Decimal("0.5"),
    )

    balance.refresh_from_db()
    assert purchase["spent"] == Decimal("0.012")
    assert first["proceeds"] == second["proceeds"] == Decimal("0.006")
    assert first["balance"] == Decimal("0.006")
    assert second["balance"] == balance.amount == Decimal("0.012")
    assert not Portfolio.objects.filter(pk=purchase["position"].pk).exists()


def test_buy_keeps_the_last_balance_decimal_place(user):
    balance = Balance.objects.create(user=user, amount=Decimal("1"))
    add_snapshot(price=0.000000000001)

    result = PortfolioService.buy(
        user=user,
        symbol="BTC",
        amount=Decimal("0.000000000000000001"),
    )

    balance.refresh_from_db()
    assert result["spent"] == Decimal("0.000000000000000000000000000001")
    assert balance.amount == Decimal("0." + "9" * 30)
    assert result["balance"] == balance.amount


def test_sale_keeps_balance_and_position_last_decimal_places(user):
    balance = Balance.objects.create(
        user=user,
        amount=Decimal("0." + "9" * 29 + "8"),
    )
    add_snapshot(price=0.000000000001)
    position = Portfolio.objects.create(
        user=user,
        symbol="BTC",
        amount=Decimal("999999999999.999999999999999999"),
        buy_price=Decimal("1"),
    )

    result = PortfolioService.sell(
        user=user,
        position_id=position.pk,
        amount=Decimal("0.000000000000000001"),
    )

    balance.refresh_from_db()
    position.refresh_from_db()
    assert result["proceeds"] == Decimal("0.000000000000000000000000000001")
    assert balance.amount == Decimal("0." + "9" * 30)
    assert position.amount == Decimal("999999999999.999999999999999998")


def test_buy_rolls_back_balance_when_position_creation_fails_after_write(
    user, balance, monkeypatch
):
    add_snapshot(price=10)
    original_create = Portfolio.objects.create

    def create_then_fail(**kwargs):
        original_create(**kwargs)
        raise RuntimeError("forced failure after position write")

    monkeypatch.setattr(Portfolio.objects, "create", create_then_fail)

    with pytest.raises(RuntimeError, match="forced failure"):
        PortfolioService.buy(user=user, symbol="BTC", amount=Decimal("2"))

    balance.refresh_from_db()
    assert balance.amount == Decimal("100")
    assert not Portfolio.objects.filter(user=user).exists()


def test_sell_rolls_back_position_when_balance_write_fails_after_write(
    user, monkeypatch
):
    balance = Balance.objects.create(user=user, amount=Decimal("5"))
    add_snapshot(price=10)
    position = Portfolio.objects.create(
        user=user,
        symbol="BTC",
        amount=Decimal("2"),
        buy_price=Decimal("8"),
    )
    original_save = Balance.save

    def save_then_fail(instance, *args, **kwargs):
        original_save(instance, *args, **kwargs)
        raise RuntimeError("forced failure after balance write")

    monkeypatch.setattr(Balance, "save", save_then_fail)

    with pytest.raises(RuntimeError, match="forced failure"):
        PortfolioService.sell(
            user=user,
            position_id=position.pk,
            amount=Decimal("0.5"),
        )

    balance.refresh_from_db()
    position.refresh_from_db()
    assert balance.amount == Decimal("5")
    assert position.amount == Decimal("2")


def _wait_for_postgresql_lock_wait(pid: int, timeout: float = 10) -> bool:
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s",
                [pid],
            )
            row = cursor.fetchone()
        if row is not None and row[0] == "Lock":
            return True
        Event().wait(0.01)
    return False


def _run_overlapping_trades(
    *,
    first_operation: Callable[[], object],
    second_operation: Callable[[], object],
    monkeypatch,
) -> tuple[object, object]:
    first_holds_locks = Event()
    release_first = Event()
    second_pid_ready = Event()
    second_lock_attempted = Event()
    second_pids: list[int] = []
    thread_state = local()
    original_price_lookup = portfolio_service._latest_execution_price

    def pause_first_trade_after_locks(symbol: str) -> Decimal:
        if getattr(thread_state, "pause_after_locks", False):
            first_holds_locks.set()
            if not release_first.wait(10):
                raise TimeoutError("Первая операция не получила разрешение продолжить")
        return original_price_lookup(symbol)

    def observe_lock_attempt(execute, sql, params, many, context):
        if "FOR UPDATE" in sql.upper():
            second_lock_attempted.set()
        return execute(sql, params, many, context)

    def capture_result(operation: Callable[[], object]) -> object:
        try:
            return operation()
        except Exception as exc:
            return exc

    def invoke(operation: Callable[[], object], *, first: bool) -> object:
        connections.close_all()
        thread_state.pause_after_locks = first
        db = connections["default"]
        try:
            if first:
                return capture_result(operation)
            with db.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                second_pids.append(cursor.fetchone()[0])
            second_pid_ready.set()
            with db.execute_wrapper(observe_lock_attempt):
                return capture_result(operation)
        finally:
            connections.close_all()

    monkeypatch.setattr(
        portfolio_service,
        "_latest_execution_price",
        pause_first_trade_after_locks,
    )
    second_future: Future[object] | None = None
    with ThreadPoolExecutor(
        max_workers=2, thread_name_prefix="portfolio-trade"
    ) as pool:
        first_future = pool.submit(invoke, first_operation, first=True)
        try:
            if not first_holds_locks.wait(10):
                first_result = first_future.result(timeout=1)
                raise AssertionError(
                    f"Первая операция завершилась до точки блокировки: {first_result!r}"
                )
            second_future = pool.submit(invoke, second_operation, first=False)
            assert second_pid_ready.wait(10), "Второй backend не был запущен"
            assert second_lock_attempted.wait(10), (
                "Второй запрос не запросил блокировку"
            )
            assert _wait_for_postgresql_lock_wait(second_pids[0]), (
                "PostgreSQL не показал ожидание блокировки вторым backend"
            )
        finally:
            release_first.set()

        first_result = first_future.result(timeout=15)
        assert second_future is not None
        second_result = second_future.result(timeout=15)
    return first_result, second_result


def test_concurrent_buys_are_serialized_by_postgresql_balance_lock(user, monkeypatch):
    balance = Balance.objects.create(user=user, amount=Decimal("10"))
    add_snapshot(price=6)

    first, second = _run_overlapping_trades(
        first_operation=lambda: PortfolioService.buy(
            user=user,
            symbol="BTC",
            amount=Decimal("1"),
        ),
        second_operation=lambda: PortfolioService.buy(
            user=user,
            symbol="BTC",
            amount=Decimal("1"),
        ),
        monkeypatch=monkeypatch,
    )

    assert isinstance(first, dict)
    assert isinstance(first["position"], Portfolio)
    assert first["spent"] == Decimal("6")
    assert isinstance(second, InsufficientBalanceError)
    balance.refresh_from_db()
    assert balance.amount == Decimal("4")
    assert Portfolio.objects.filter(user=user).count() == 1


def test_concurrent_sales_of_one_position_are_serialized_by_postgresql_locks(
    user, monkeypatch
):
    balance = Balance.objects.create(user=user, amount=Decimal("0"))
    add_snapshot(price=10)
    position = Portfolio.objects.create(
        user=user,
        symbol="BTC",
        amount=Decimal("1"),
        buy_price=Decimal("8"),
    )

    first, second = _run_overlapping_trades(
        first_operation=lambda: PortfolioService.sell(
            user=user,
            position_id=position.pk,
            amount=Decimal("0.75"),
        ),
        second_operation=lambda: PortfolioService.sell(
            user=user,
            position_id=position.pk,
            amount=Decimal("0.75"),
        ),
        monkeypatch=monkeypatch,
    )

    assert isinstance(first, dict)
    assert first["remaining_amount"] == Decimal("0.25")
    assert first["proceeds"] == Decimal("7.5")
    assert isinstance(second, InsufficientPositionAmountError)
    balance.refresh_from_db()
    position.refresh_from_db()
    assert balance.amount == Decimal("7.5")
    assert position.amount == Decimal("0.25")


@pytest.mark.parametrize(
    "amount",
    [
        Decimal("0"),
        Decimal("-1"),
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("0.0000000000000000001"),
        Decimal("1000000000000"),
    ],
)
def test_buy_rejects_nonpositive_nonfinite_or_unstorable_amount(user, balance, amount):
    add_snapshot(price=1)

    with pytest.raises(InvalidPortfolioInputError):
        PortfolioService.buy(user=user, symbol="BTC", amount=amount)

    balance.refresh_from_db()
    assert balance.amount == Decimal("100")
    assert not Portfolio.objects.filter(user=user).exists()


def test_buy_rejects_invalid_symbol(user, balance):
    add_snapshot(price=1)

    with pytest.raises(InvalidPortfolioInputError):
        PortfolioService.buy(user=user, symbol="   ", amount=Decimal("1"))

    balance.refresh_from_db()
    assert balance.amount == Decimal("100")
