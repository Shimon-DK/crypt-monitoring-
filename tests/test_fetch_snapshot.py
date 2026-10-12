from io import StringIO
from typing import Protocol, cast
from unittest.mock import Mock

import pytest
import requests
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connection
from django.db.models import Manager

from crypto.models import CoinPrice, Snapshot
from service import CryptoAnalysisService

pytestmark = pytest.mark.django_db(transaction=True)


class SnapshotWithPrices(Protocol):
    prices: Manager[CoinPrice]


def snapshot_prices(snapshot: Snapshot) -> Manager[CoinPrice]:
    return cast(SnapshotWithPrices, snapshot).prices


@pytest.fixture(autouse=True)
def require_postgresql_and_block_http(monkeypatch):
    assert connection.vendor == "postgresql"
    http_get = Mock(side_effect=AssertionError("Unexpected external HTTP request"))
    monkeypatch.setattr("providers.requests.get", http_get)
    return http_get


@pytest.fixture
def api_get(require_postgresql_and_block_http, coingecko_api_response):
    response = Mock()
    response.json.return_value = coingecko_api_response
    require_postgresql_and_block_http.side_effect = None
    require_postgresql_and_block_http.return_value = response
    return require_postgresql_and_block_http


@pytest.mark.parametrize(
    ("arguments", "source"),
    [((), "cmc"), (("--source", "cmc"), "cmc"),
     (("--source", "coingecko"), "coingecko")],
)
def test_source_selection_and_existing_provider_parsing(
    arguments, source, api_get, coinmarketcap_api_response, monkeypatch
):
    if source == "cmc":
        monkeypatch.setenv("COINMARKETCAP_API_KEY", "test-cmc-key")
        api_get.return_value.json.return_value = coinmarketcap_api_response

    call_command("fetch_snapshot", *arguments, stdout=StringIO())

    assert Snapshot.objects.count() == 1
    assert CoinPrice.objects.count() == 2
    if source == "cmc":
        assert "coinmarketcap.com" in api_get.call_args.args[0]
        assert api_get.call_args.kwargs["headers"] == {
            "X-CMC_PRO_API_KEY": "test-cmc-key"
        }
        assert list(CoinPrice.objects.order_by("id").values_list("symbol", flat=True)) == [
            "BTC", "ETH"
        ]
    else:
        assert "coingecko.com" in api_get.call_args.args[0]
        assert list(CoinPrice.objects.order_by("id").values_list("symbol", flat=True)) == [
            "btc", "eth"
        ]


def test_invalid_source_is_rejected_without_provider_or_snapshot(
    require_postgresql_and_block_http
):
    with pytest.raises(CommandError, match="invalid choice"):
        call_command("fetch_snapshot", "--source", "invalid", stdout=StringIO())

    require_postgresql_and_block_http.assert_not_called()
    assert not Snapshot.objects.exists()


def test_invalid_programmatic_source_is_rejected_without_provider_or_snapshot(
    require_postgresql_and_block_http
):
    with pytest.raises(CommandError, match="source должен быть coingecko или cmc"):
        call_command("fetch_snapshot", source="invalid", stdout=StringIO())

    require_postgresql_and_block_http.assert_not_called()
    assert not Snapshot.objects.exists()


def test_cmc_requires_existing_environment_key(monkeypatch, require_postgresql_and_block_http):
    monkeypatch.delenv("COINMARKETCAP_API_KEY", raising=False)

    with pytest.raises(CommandError, match="COINMARKETCAP_API_KEY"):
        call_command("fetch_snapshot", "--source", "cmc", stdout=StringIO())

    require_postgresql_and_block_http.assert_not_called()
    assert not Snapshot.objects.exists()


def test_success_persists_every_coin_with_all_fields_and_outputs_after_commit(
    api_get, coingecko_api_response, monkeypatch
):
    solana = dict(coingecko_api_response[0])
    solana.update(name="Solana", symbol="SoL", current_price=60.25,
                  price_change_percentage_24h=1.25, total_volume=2_000,
                  market_cap=6_000)
    dogecoin = dict(coingecko_api_response[0])
    dogecoin.update(name="Dogecoin", symbol="DOGE", current_price=10.0,
                    price_change_percentage_24h=-7.5, total_volume=500,
                    market_cap=1_000)
    api_get.return_value.json.return_value = [
        *coingecko_api_response, solana, dogecoin
    ]
    requested_top = []
    original_run = CryptoAnalysisService.run

    def run_with_top_recording(self, top):
        requested_top.append(top)
        return original_run(self, top)

    monkeypatch.setattr(CryptoAnalysisService, "run", run_with_top_recording)

    class OutputOutsideTransaction(StringIO):
        def write(self, value):
            assert not connection.in_atomic_block
            return super().write(value)

    def get_outside_transaction(*args, **kwargs):
        assert not connection.in_atomic_block
        return response

    response = api_get.return_value
    api_get.side_effect = get_outside_transaction
    output = OutputOutsideTransaction()
    call_command("fetch_snapshot", "--source", "coingecko", stdout=output)

    snapshot = Snapshot.objects.get()
    assert requested_top == [3]
    assert snapshot_prices(snapshot).count() == 4
    assert list(snapshot_prices(snapshot).order_by("id").values(
        "name", "symbol", "price", "change_24h", "total_volume", "market_cap"
    )) == [
        {
            "name": "Bitcoin", "symbol": "btc", "price": 100.0,
            "change_24h": 4.5, "total_volume": 1_000.0,
            "market_cap": 10_000.0,
        },
        {
            "name": "Ethereum", "symbol": "eth", "price": 80.0,
            "change_24h": -2.0, "total_volume": 2_000.0,
            "market_cap": 8_000.0,
        },
        {
            "name": "Solana", "symbol": "SoL", "price": 60.25,
            "change_24h": 1.25, "total_volume": 2_000.0,
            "market_cap": 6_000.0,
        },
        {
            "name": "Dogecoin", "symbol": "DOGE", "price": 10.0,
            "change_24h": -7.5, "total_volume": 500.0,
            "market_cap": 1_000.0,
        },
    ]
    assert str(snapshot.pk) in output.getvalue()
    assert "4" in output.getvalue()


def test_second_run_creates_an_independent_snapshot(api_get):
    call_command("fetch_snapshot", "--source", "coingecko", stdout=StringIO())
    call_command("fetch_snapshot", "--source", "coingecko", stdout=StringIO())

    snapshots = list(Snapshot.objects.order_by("id"))
    assert len(snapshots) == 2
    assert snapshots[0].pk != snapshots[1].pk
    assert [snapshot_prices(snapshot).count() for snapshot in snapshots] == [2, 2]
    assert CoinPrice.objects.count() == 4


def test_provider_failure_creates_no_snapshot_or_success_output(
    api_get, monkeypatch
):
    api_get.side_effect = requests.exceptions.RequestException("network unavailable")
    monkeypatch.setattr("providers.time.sleep", lambda _: None)
    output = StringIO()

    with pytest.raises(CommandError, match="Не удалось получить данные"):
        call_command("fetch_snapshot", "--source", "coingecko", stdout=output)

    assert api_get.call_count == 3
    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()
    assert output.getvalue() == ""


def test_empty_analysis_creates_no_snapshot_or_success_output(api_get):
    api_get.return_value.json.return_value = []
    output = StringIO()

    with pytest.raises(CommandError, match="Провайдер не вернул монеты"):
        call_command("fetch_snapshot", "--source", "coingecko", stdout=output)

    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()
    assert output.getvalue() == ""


def test_database_failure_after_coin_insert_rolls_back_entire_snapshot(
    api_get, monkeypatch
):
    original_bulk_create = CoinPrice.objects.bulk_create

    def fail_after_first_insert(coins):
        original_bulk_create(coins[:1])
        raise DatabaseError("simulated persistence failure")

    monkeypatch.setattr(CoinPrice.objects, "bulk_create", fail_after_first_insert)
    output = StringIO()

    with pytest.raises(CommandError, match="Не удалось сохранить снимок рынка"):
        call_command("fetch_snapshot", "--source", "coingecko", stdout=output)

    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()
    assert output.getvalue() == ""


def test_duplicate_symbol_with_different_case_rolls_back_all_rows(api_get):
    first = dict(api_get.return_value.json.return_value[0], symbol="BTC")
    second = dict(api_get.return_value.json.return_value[1], symbol="btc")
    api_get.return_value.json.return_value = [first, second]
    output = StringIO()

    with pytest.raises(CommandError, match="Не удалось сохранить снимок рынка"):
        call_command("fetch_snapshot", "--source", "coingecko", stdout=output)

    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()
    assert output.getvalue() == ""


@pytest.mark.parametrize(("field", "length"), [("name", 101), ("symbol", 21)])
def test_overlong_coin_field_rolls_back_snapshot(api_get, field, length):
    api_get.return_value.json.return_value[1][field] = "X" * length
    output = StringIO()

    with pytest.raises(CommandError, match="Не удалось сохранить снимок рынка"):
        call_command("fetch_snapshot", "--source", "coingecko", stdout=output)

    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()
    assert output.getvalue() == ""
