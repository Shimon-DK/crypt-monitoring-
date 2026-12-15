from __future__ import annotations

import logging
from datetime import datetime
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from functools import partial
from typing import TYPE_CHECKING, TypedDict, cast

from django.db import connection, transaction

from .events import log_event
from .models import SYMBOL_MAX_LENGTH, Balance, CoinPrice, Portfolio, Snapshot

if TYPE_CHECKING:
    from django.contrib.auth.models import User

_DECIMAL_CONTEXT_PRECISION = 70
_PORTFOLIO_PRICE_DECIMAL_PLACES = 12
_PORTFOLIO_AMOUNT_QUANTUM = Decimal("0.000000000000000001")
_PORTFOLIO_PRICE_QUANTUM = Decimal(1).scaleb(-_PORTFOLIO_PRICE_DECIMAL_PLACES)
_BALANCE_QUANTUM = Decimal("0.000000000000000000000000000001")
_MAX_PORTFOLIO_AMOUNT = Decimal("1000000000000")
_MAX_PORTFOLIO_PRICE = Decimal("1000000000000000000")
_MAX_BALANCE_AMOUNT = Decimal("1000000000000000000000000000000")


class PortfolioServiceError(Exception):
    """Базовая ошибка операции с портфелем."""


class InvalidPortfolioInputError(PortfolioServiceError, ValueError):
    """Входное значение нельзя сохранить без потери точности."""


class InsufficientBalanceError(PortfolioServiceError, ValueError):
    """Для покупки недостаточно средств."""


class BalanceNotInitializedError(PortfolioServiceError):
    """Для пользователя еще не создан баланс."""


class PortfolioPositionNotFoundError(PortfolioServiceError):
    """Позиция не найдена у указанного пользователя."""


class InsufficientPositionAmountError(PortfolioServiceError, ValueError):
    """Для продажи указано больше монет, чем есть в позиции."""


class MarketPriceNotFoundError(PortfolioServiceError):
    """В последнем снимке нет цены запрошенного символа."""


class InvalidMarketPriceError(PortfolioServiceError, ValueError):
    """Цена последнего снимка не может быть исполнена."""


class BalanceAmountOverflowError(PortfolioServiceError, OverflowError):
    """Результат операции не помещается в поле Balance.amount."""


class BuyResult(TypedDict):
    position: Portfolio
    price: Decimal
    spent: Decimal
    balance: Decimal


class SellResult(TypedDict):
    position_id: int
    amount_sold: Decimal
    price: Decimal
    proceeds: Decimal
    remaining_amount: Decimal | None
    balance: Decimal


class PortfolioPositionView(TypedDict):
    id: int
    symbol: str
    amount: Decimal
    buy_price: Decimal
    bought_at: datetime
    current_price: Decimal | None
    current_value: Decimal | None
    unrealized_profit_loss: Decimal | None


class PortfolioPage(TypedDict):
    results: list[PortfolioPositionView]
    count: int


class PortfolioSummary(TypedDict):
    cash_balance: Decimal
    cost_basis: Decimal
    holdings_value: Decimal | None
    total_value: Decimal | None
    unrealized_profit_loss: Decimal | None
    unpriced_positions: int


def _validate_user(user: User) -> None:
    if user.pk is None:
        raise InvalidPortfolioInputError("Пользователь должен быть сохранен")


def _validate_symbol(symbol: str) -> str:
    if not isinstance(symbol, str):
        raise InvalidPortfolioInputError("Символ должен быть строкой")
    normalized = symbol.strip().upper()
    if not normalized or len(normalized) > SYMBOL_MAX_LENGTH:
        raise InvalidPortfolioInputError(
            f"Символ должен содержать от 1 до {SYMBOL_MAX_LENGTH} символов"
        )
    return normalized


def _validate_amount(amount: Decimal) -> Decimal:
    if not isinstance(amount, Decimal) or not amount.is_finite() or amount <= 0:
        raise InvalidPortfolioInputError("Количество должно быть конечным и больше 0")
    try:
        with localcontext() as context:
            context.prec = _DECIMAL_CONTEXT_PRECISION
            exact_amount = amount.quantize(
                _PORTFOLIO_AMOUNT_QUANTUM,
                rounding=ROUND_DOWN,
            )
    except InvalidOperation as exc:
        raise InvalidPortfolioInputError(
            "Количество превышает допустимую точность"
        ) from exc
    if exact_amount != amount or amount >= _MAX_PORTFOLIO_AMOUNT:
        raise InvalidPortfolioInputError(
            "Количество не помещается в Portfolio.amount без округления"
        )
    return exact_amount


def _normalize_market_price(raw_price: float) -> Decimal:
    try:
        price_value = Decimal(str(raw_price))
        if not price_value.is_finite() or price_value <= 0:
            raise InvalidMarketPriceError(
                "Рыночная цена должна быть конечной и больше 0"
            )
        with localcontext() as context:
            context.prec = _DECIMAL_CONTEXT_PRECISION
            price = price_value.quantize(
                _PORTFOLIO_PRICE_QUANTUM,
                rounding=ROUND_HALF_UP,
            )
    except InvalidOperation as exc:
        raise InvalidMarketPriceError(
            "Рыночную цену нельзя округлить до точности Portfolio.buy_price"
        ) from exc
    if price <= 0 or price >= _MAX_PORTFOLIO_PRICE:
        raise InvalidMarketPriceError(
            "Рыночная цена не помещается в Portfolio.buy_price"
        )
    return price


def _latest_execution_price(symbol: str) -> Decimal:
    snapshot = Snapshot.objects.order_by("-created_at", "-id").first()
    if snapshot is None:
        raise MarketPriceNotFoundError("Нет снимков с рыночными ценами")

    coin_price = (
        CoinPrice.objects.filter(snapshot_id=snapshot.pk, symbol__iexact=symbol)
        .order_by("id")
        .first()
    )
    if coin_price is None:
        raise MarketPriceNotFoundError(
            "В последнем снимке нет цены запрошенного символа"
        )
    return _normalize_market_price(coin_price.price)


def _quoted_table(
    model: type[Balance] | type[Portfolio] | type[Snapshot] | type[CoinPrice],
) -> str:
    return connection.ops.quote_name(model._meta.db_table)


def _price_join_sql() -> tuple[str, tuple[int, int, Decimal, int]]:
    snapshot_table = _quoted_table(Snapshot)
    coin_price_table = _quoted_table(CoinPrice)
    join_sql = f"""
        LEFT JOIN LATERAL (
            SELECT snapshot.id
            FROM {snapshot_table} AS snapshot
            ORDER BY snapshot.created_at DESC, snapshot.id DESC
            LIMIT 1
        ) AS latest_snapshot ON TRUE
        LEFT JOIN LATERAL (
            SELECT CASE
                WHEN coin_price.price > 0
                 AND coin_price.price < 'Infinity'::double precision
                 AND ROUND(
                     coin_price.price::text::numeric, %s
                 ) > 0
                 AND ROUND(
                     coin_price.price::text::numeric, %s
                 ) < %s
                THEN ROUND(coin_price.price::text::numeric, %s)
                ELSE NULL
            END AS current_price
            FROM {coin_price_table} AS coin_price
            WHERE coin_price.snapshot_id = latest_snapshot.id
              AND LOWER(coin_price.symbol) = LOWER(portfolio.symbol)
            ORDER BY coin_price.id
            LIMIT 1
        ) AS market_price ON TRUE
    """
    params = (
        _PORTFOLIO_PRICE_DECIMAL_PLACES,
        _PORTFOLIO_PRICE_DECIMAL_PLACES,
        _MAX_PORTFOLIO_PRICE,
        _PORTFOLIO_PRICE_DECIMAL_PLACES,
    )
    return join_sql, params


def _validate_page(*, limit: int, offset: int) -> None:
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or limit <= 0
        or isinstance(offset, bool)
        or not isinstance(offset, int)
        or offset < 0
    ):
        raise InvalidPortfolioInputError(
            "Лимит должен быть больше 0, а смещение не может быть отрицательным"
        )


def _trade_value(amount: Decimal, price: Decimal) -> Decimal:
    with localcontext() as context:
        context.prec = _DECIMAL_CONTEXT_PRECISION
        return amount * price


def _validate_balance_amount(amount: Decimal) -> Decimal:
    try:
        with localcontext() as context:
            context.prec = _DECIMAL_CONTEXT_PRECISION
            exact_amount = amount.quantize(_BALANCE_QUANTUM, rounding=ROUND_DOWN)
    except InvalidOperation as exc:
        raise BalanceAmountOverflowError(
            "Результат операции превышает точность Balance.amount"
        ) from exc
    if exact_amount != amount or amount < 0 or amount >= _MAX_BALANCE_AMOUNT:
        raise BalanceAmountOverflowError(
            "Результат операции не помещается в Balance.amount"
        )
    return exact_amount


class PortfolioService:
    @staticmethod
    def count_positions(*, user: User) -> int:
        _validate_user(user)
        portfolio_table = _quoted_table(Portfolio)
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM {portfolio_table} WHERE user_id = %s",
                [user.pk],
            )
            return cast(int, cursor.fetchone()[0])

    @staticmethod
    def list_positions(
        *, user: User, limit: int, offset: int, count: int | None = None
    ) -> PortfolioPage:
        _validate_user(user)
        _validate_page(limit=limit, offset=offset)

        portfolio_table = _quoted_table(Portfolio)
        price_join_sql, price_params = _price_join_sql()
        query = f"""
            SELECT portfolio.id,
                   portfolio.symbol,
                   portfolio.amount,
                   portfolio.buy_price,
                   portfolio.bought_at,
                   market_price.current_price
            FROM {portfolio_table} AS portfolio
            {price_join_sql}
            WHERE portfolio.user_id = %s
            ORDER BY portfolio.id
            LIMIT %s OFFSET %s
        """
        with connection.cursor() as cursor:
            if count is None:
                cursor.execute(
                    f"SELECT COUNT(*) FROM {portfolio_table} WHERE user_id = %s",
                    [user.pk],
                )
                count = cast(int, cursor.fetchone()[0])
            cursor.execute(query, [*price_params, user.pk, limit, offset])
            rows = cursor.fetchall()

        results: list[PortfolioPositionView] = []
        for row in rows:
            position_id = cast(int, row[0])
            amount = cast(Decimal, row[2])
            buy_price = cast(Decimal, row[3])
            current_price = cast(Decimal | None, row[5])
            current_value: Decimal | None = None
            unrealized_profit_loss: Decimal | None = None
            if current_price is not None:
                current_value = _trade_value(amount, current_price)
                cost_basis = _trade_value(amount, buy_price)
                with localcontext() as context:
                    context.prec = _DECIMAL_CONTEXT_PRECISION
                    unrealized_profit_loss = current_value - cost_basis
            results.append(
                {
                    "id": position_id,
                    "symbol": cast(str, row[1]),
                    "amount": amount,
                    "buy_price": buy_price,
                    "bought_at": cast(datetime, row[4]),
                    "current_price": current_price,
                    "current_value": current_value,
                    "unrealized_profit_loss": unrealized_profit_loss,
                }
            )
        return {"results": results, "count": count}

    @staticmethod
    def summary(*, user: User) -> PortfolioSummary:
        _validate_user(user)
        balance_table = _quoted_table(Balance)
        portfolio_table = _quoted_table(Portfolio)
        price_join_sql, price_params = _price_join_sql()
        query = f"""
            SELECT balance.amount,
                   COALESCE(
                       SUM(portfolio.amount * portfolio.buy_price), 0::numeric
                   ) AS cost_basis,
                   COALESCE(
                       SUM(portfolio.amount * market_price.current_price),
                       0::numeric
                   ) AS holdings_value,
                   COUNT(portfolio.id) FILTER (
                       WHERE market_price.current_price IS NULL
                   ) AS unpriced_positions
            FROM {balance_table} AS balance
            LEFT JOIN {portfolio_table} AS portfolio
              ON portfolio.user_id = balance.user_id
            {price_join_sql}
            WHERE balance.user_id = %s
            GROUP BY balance.amount
        """
        with connection.cursor() as cursor:
            cursor.execute(query, [*price_params, user.pk])
            row = cursor.fetchone()

        if row is None:
            raise BalanceNotInitializedError("Для пользователя не создан баланс")

        cash_balance = cast(Decimal, row[0])
        cost_basis = cast(Decimal, row[1])
        holdings_value = cast(Decimal, row[2])
        unpriced_positions = cast(int, row[3])
        if unpriced_positions:
            return {
                "cash_balance": cash_balance,
                "cost_basis": cost_basis,
                "holdings_value": None,
                "total_value": None,
                "unrealized_profit_loss": None,
                "unpriced_positions": unpriced_positions,
            }

        with localcontext() as context:
            context.prec = _DECIMAL_CONTEXT_PRECISION
            total_value = cash_balance + holdings_value
            unrealized_profit_loss = holdings_value - cost_basis
        return {
            "cash_balance": cash_balance,
            "cost_basis": cost_basis,
            "holdings_value": holdings_value,
            "total_value": total_value,
            "unrealized_profit_loss": unrealized_profit_loss,
            "unpriced_positions": unpriced_positions,
        }

    @staticmethod
    def buy(*, user: User, symbol: str, amount: Decimal) -> BuyResult:
        _validate_user(user)
        normalized_symbol = _validate_symbol(symbol)
        quantity = _validate_amount(amount)

        with transaction.atomic():
            try:
                balance = Balance.objects.select_for_update().get(user=user)
            except Balance.DoesNotExist as exc:
                raise BalanceNotInitializedError(
                    "Для пользователя не создан баланс"
                ) from exc

            price = _latest_execution_price(normalized_symbol)
            spent = _trade_value(quantity, price)
            if balance.amount < spent:
                log_event(
                    logging.WARNING,
                    "buy_rejected",
                    user_id=user.pk,
                    symbol=normalized_symbol,
                )
                raise InsufficientBalanceError("Недостаточно средств для покупки")

            with localcontext() as context:
                context.prec = _DECIMAL_CONTEXT_PRECISION
                amount_after_purchase = balance.amount - spent
            balance.amount = _validate_balance_amount(amount_after_purchase)
            balance.save(update_fields=["amount"])
            position = Portfolio.objects.create(
                user=user,
                symbol=normalized_symbol,
                amount=quantity,
                buy_price=price,
            )
            transaction.on_commit(
                partial(
                    log_event,
                    logging.INFO,
                    "buy_coin",
                    user_id=user.pk,
                    symbol=normalized_symbol,
                ),
                robust=True,
            )

        return {
            "position": position,
            "price": price,
            "spent": spent,
            "balance": balance.amount,
        }

    @staticmethod
    def sell(*, user: User, position_id: int, amount: Decimal) -> SellResult:
        _validate_user(user)
        quantity = _validate_amount(amount)
        if (
            isinstance(position_id, bool)
            or not isinstance(position_id, int)
            or position_id <= 0
        ):
            raise InvalidPortfolioInputError(
                "ID позиции должен быть положительным целым числом"
            )

        with transaction.atomic():
            try:
                balance = Balance.objects.select_for_update().get(user=user)
            except Balance.DoesNotExist as exc:
                raise BalanceNotInitializedError(
                    "Для пользователя не создан баланс"
                ) from exc

            try:
                position = Portfolio.objects.select_for_update().get(
                    user=user,
                    pk=position_id,
                )
            except Portfolio.DoesNotExist as exc:
                raise PortfolioPositionNotFoundError("Позиция не найдена") from exc

            if quantity > position.amount:
                log_event(
                    logging.WARNING,
                    "sell_rejected",
                    user_id=user.pk,
                    symbol=position.symbol,
                )
                raise InsufficientPositionAmountError(
                    "Количество продажи превышает остаток позиции"
                )

            price = _latest_execution_price(position.symbol)
            proceeds = _trade_value(quantity, price)
            with localcontext() as context:
                context.prec = _DECIMAL_CONTEXT_PRECISION
                amount_after_sale = balance.amount + proceeds
                remaining_amount = position.amount - quantity
            new_balance = _validate_balance_amount(amount_after_sale)

            if remaining_amount == 0:
                position.delete()
                result_remaining_amount = None
            else:
                position.amount = remaining_amount
                position.save(update_fields=["amount"])
                result_remaining_amount = remaining_amount

            balance.amount = new_balance
            balance.save(update_fields=["amount"])
            transaction.on_commit(
                partial(
                    log_event,
                    logging.INFO,
                    "sell_position",
                    user_id=user.pk,
                    symbol=position.symbol,
                ),
                robust=True,
            )

        return {
            "position_id": position_id,
            "amount_sold": quantity,
            "price": price,
            "proceeds": proceeds,
            "remaining_amount": result_remaining_amount,
            "balance": balance.amount,
        }
