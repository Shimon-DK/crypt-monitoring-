"""События CRYPT-17 на изолированных БД, без работающего ELK."""

import json
import logging
from datetime import datetime
from decimal import Decimal
from io import StringIO
from threading import Event, current_thread
from unittest.mock import Mock

import pytest
from django.db import transaction
from requests.exceptions import Timeout
from rest_framework.test import APIClient

from crypto import events, services, tasks
from crypto.logstash import LogstashHandler
from crypto.models import Balance, CoinPrice, Snapshot
from crypto.portfolio_service import (
    InsufficientBalanceError,
    InsufficientPositionAmountError,
    PortfolioService,
)
from providers import CoinGeckoProvider, ProviderUnavailableError


@pytest.fixture
def stream(monkeypatch):
    buffer = StringIO()
    handler = logging.StreamHandler(buffer)
    handler.setFormatter(events.EventFormatter())
    monkeypatch.setattr(events.logger, "handlers", [handler])
    return buffer


def entries(stream):
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def names(stream):
    return [row["event"] for row in entries(stream)]


@pytest.fixture
def trader(django_user_model):
    user = django_user_model.objects.create_user(username="events-test")
    Balance.objects.create(user=user, amount=Decimal("100"))
    CoinPrice.objects.create(
        snapshot=Snapshot.objects.create(),
        name="Bitcoin",
        symbol="BTC",
        price=10,
        change_24h=0,
        total_volume=0,
        market_cap=0,
    )
    return user


@pytest.mark.django_db(transaction=True)
def test_trade_logs_only_committed_changes(trader, stream):
    for rollback in (True, False):
        with transaction.atomic():
            bought = PortfolioService.buy(
                user=trader, symbol="btc", amount=Decimal("2")
            )
            assert not names(stream)
            transaction.set_rollback(rollback)
        assert names(stream) == ([] if rollback else ["buy_coin"])

    pk = bought["position"].pk
    for rollback in (True, False, False):
        with transaction.atomic():
            PortfolioService.sell(user=trader, position_id=pk, amount=Decimal("1"))
            transaction.set_rollback(rollback)
        if rollback:
            assert names(stream) == ["buy_coin"]
    assert names(stream) == ["buy_coin", "sell_position", "sell_position"]
    for row in entries(stream):
        assert row["level"] == "INFO"
        assert row["user_id"] == trader.pk and row["symbol"] == "BTC"
        assert row["logger"] == "crypto.events"
        assert datetime.fromisoformat(row["timestamp"]).tzinfo
        assert not row["message"].startswith("{")
    assert "куплены" in stream.getvalue()


@pytest.mark.django_db
def test_expected_trade_refusals(trader, stream):
    with pytest.raises(InsufficientBalanceError):
        PortfolioService.buy(user=trader, symbol="BTC", amount=Decimal("20"))
    position = PortfolioService.buy(user=trader, symbol="BTC", amount=Decimal("1"))
    with pytest.raises(InsufficientPositionAmountError):
        PortfolioService.sell(
            user=trader, position_id=position["position"].pk, amount=Decimal("2")
        )
    assert names(stream) == ["buy_rejected", "sell_rejected"]
    assert all(row["level"] == "WARNING" for row in entries(stream))


@pytest.mark.django_db
def test_validate_symbol_one_call_and_no_credentials(trader, stream, monkeypatch):
    provider = CoinGeckoProvider(api_key="sensitive-marker")
    check = Mock(
        side_effect=[False, ProviderUnavailableError("sensitive-marker"), True]
    )
    monkeypatch.setattr(provider, "symbol_exists", check)
    for error in (services.UnknownSymbolError, ProviderUnavailableError):
        with pytest.raises(error):
            services.add_watchlist_item(user=trader, symbol="btc", provider=provider)
    services.add_watchlist_item(user=trader, symbol="btc", provider=provider)
    assert check.call_count == 3
    assert names(stream) == [
        "validate_symbol",
        "symbol_unknown",
        "validate_symbol",
        "provider_error",
        "validate_symbol",
    ]
    assert [row["level"] for row in entries(stream)] == [
        "INFO",
        "WARNING",
        "INFO",
        "ERROR",
        "INFO",
    ]
    assert all(
        row["provider"] == "coingecko" and row["symbol"] == "BTC"
        for row in entries(stream)
    )
    assert "sensitive-marker" not in stream.getvalue()


@pytest.mark.django_db
def test_snapshot_attempts(stream, snapshot_lease, monkeypatch):
    collect = Mock(
        side_effect=[
            Timeout("sensitive-marker"),
            {"snapshot_id": 1},
            ValueError("sensitive-marker"),
        ]
    )
    monkeypatch.setattr(tasks, "collect_market_snapshot", collect)
    assert tasks.collect_snapshot.apply(throw=False).successful()
    assert tasks.collect_snapshot.apply(throw=False).failed()
    snapshot_lease.acquired = False
    assert tasks.collect_snapshot.apply().get()["status"] == "skipped"
    assert names(stream) == [
        "snapshot_started",
        "snapshot_retry",
        "snapshot_started",
        "snapshot_completed",
        "snapshot_started",
        "snapshot_failed",
        "snapshot_started",
        "snapshot_skipped",
    ]
    assert [row["level"] for row in entries(stream)[1::2]] == [
        "WARNING",
        "INFO",
        "ERROR",
        "WARNING",
    ]
    assert all(row["task_id"] and row["provider"] == "cmc" for row in entries(stream))
    assert "sensitive-marker" not in stream.getvalue()


def test_api_record_never_exports_request_exception_or_extras():
    record = logging.makeLogRecord(
        {
            "name": "crypto.api.errors",
            "levelname": "ERROR",
            "msg": "sensitive-marker",
            "request": {"Cookie": "sensitive-marker"},
            "args": ("sensitive-marker",),
            "exc_info": (ValueError, ValueError("sensitive-marker"), None),
            "event_fields": {"password": "sensitive-marker"},
        }
    )
    line = events.EventFormatter().format(record)
    assert "sensitive-marker" not in line
    assert json.loads(line)["event"] == "api_error"


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["buy", "sell"])
def test_unexpected_error_uses_single_safe_api_record(
    action, trader, stream, monkeypatch
):
    log = logging.getLogger("crypto.api.errors")
    monkeypatch.setattr(log, "handlers", [*log.handlers, *events.logger.handlers])
    failure = Mock(side_effect=RuntimeError("sensitive-marker"))
    monkeypatch.setattr(PortfolioService, action, failure)
    client = APIClient()
    client.force_authenticate(trader)
    body = {"symbol": "BTC"} if action == "buy" else {"position_id": 1}
    response = client.post(
        f"/api/v1/portfolio/{action}/", {**body, "amount": "1"}, format="json"
    )
    assert response.status_code == 500
    assert names(stream) == [action + "_failed"]
    row = entries(stream)[0]
    assert row["level"] == "ERROR" and row["user_id"] == trader.pk
    assert "sensitive-marker" not in stream.getvalue()


def test_invalid_context_cannot_inject_more_lines(stream):
    events.log_event(
        logging.WARNING,
        "snapshot_skipped",
        symbol="BTC\nAuthorization: sensitive-marker",
        provider="sensitive-marker",
        task_id="sensitive-marker",
    )
    assert names(stream) == ["snapshot_skipped"]
    assert "sensitive-marker" not in stream.getvalue()


def test_async_handler_retries_same_utf8_line_without_network(monkeypatch):
    # Подменяем только отправку TCP, оставляя поток и повтор библиотеки.
    handler = LogstashHandler()
    handler.setFormatter(events.EventFormatter())
    monkeypatch.setattr(events.logger, "handlers", [handler])
    attempted, received = Event(), Event()
    calls = []

    def send(batch, **kwargs):
        calls.append((current_thread(), list(batch)))
        if not attempted.is_set():
            attempted.set()
            raise ConnectionRefusedError()
        received.set()

    monkeypatch.setattr(handler._transport, "send", send)
    try:
        assert handler._worker_thread is None
        events.log_event(logging.INFO, "buy_coin", user_id=42, symbol="BTC")
        handler.flush()
        assert attempted.wait(4)
        handler.flush()
        assert received.wait(4)
    finally:
        handler.close()
    assert handler._worker_thread is None
    assert calls[0][0] is not current_thread()
    assert calls[0][1] == calls[1][1]
    (line,) = calls[1][1]
    assert line.endswith(b"\n") and line.count(b"\n") == 1
    assert json.loads(line.decode())["user_id"] == 42


def test_full_queue_and_thread_start_failure_do_not_break_logging(monkeypatch, caplog):
    handler = LogstashHandler()
    monkeypatch.setattr(events.logger, "handlers", [handler])
    start = Mock(side_effect=RuntimeError("sensitive-marker"))
    monkeypatch.setattr(handler, "_start_worker_thread", start)
    worker = Mock()
    worker._queue.qsize.return_value = 1024
    with monkeypatch.context() as local:
        local.setattr(handler, "_worker_thread", worker)
        events.log_event(logging.INFO, "buy_coin", user_id=42, symbol="BTC")
        start.assert_not_called()
        handler.shutdown()
        worker.join.assert_called_once_with(timeout=2)
    events.log_event(logging.INFO, "buy_coin", user_id=42, symbol="BTC")
    start.assert_called_once()
    assert "sensitive-marker" not in caplog.text
    handler.close()
