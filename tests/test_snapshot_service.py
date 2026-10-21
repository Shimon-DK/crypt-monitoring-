from typing import Protocol, cast
from unittest.mock import Mock

import pytest
import requests
from django.db import DatabaseError, connection
from django.db.models import Manager

from crypto.models import CoinPrice, Snapshot
from crypto.snapshot_service import SnapshotSourceError, collect_market_snapshot
from service import CryptoAnalysisService, NoDataForAnalysisError

pytestmark = pytest.mark.django_db(transaction=True)


class SnapshotWithPrices(Protocol):
    prices: Manager[CoinPrice]


def snapshot_prices(snapshot: Snapshot) -> Manager[CoinPrice]:
    return cast(SnapshotWithPrices, snapshot).prices


@pytest.fixture(autouse=True)
def require_postgresql_and_block_http(monkeypatch):
    assert connection.vendor == "postgresql"
    http_get = Mock(side_effect=AssertionError("Реальные HTTP-запросы запрещены"))
    monkeypatch.setattr("providers.requests.get", http_get)
    return http_get


@pytest.fixture
def api_get(require_postgresql_and_block_http, coingecko_api_response):
    response = Mock()
    response.json.return_value = coingecko_api_response
    require_postgresql_and_block_http.side_effect = None
    require_postgresql_and_block_http.return_value = response
    return require_postgresql_and_block_http


@pytest.mark.parametrize("source", ["cmc", "coingecko"])
def test_source_selection_and_existing_provider_parsing(
    source, api_get, coinmarketcap_api_response, monkeypatch
):
    if source == "cmc":
        monkeypatch.setenv("COINMARKETCAP_API_KEY", "test-cmc-key")
        api_get.return_value.json.return_value = coinmarketcap_api_response

    collect_market_snapshot(source=source)

    assert Snapshot.objects.count() == 1
    assert CoinPrice.objects.count() == 2
    if source == "cmc":
        assert "coinmarketcap.com" in api_get.call_args.args[0]
        assert api_get.call_args.kwargs["headers"] == {
            "X-CMC_PRO_API_KEY": "test-cmc-key"
        }
        assert list(
            CoinPrice.objects.order_by("id").values_list("symbol", flat=True)
        ) == ["BTC", "ETH"]
    else:
        assert "coingecko.com" in api_get.call_args.args[0]
        assert list(
            CoinPrice.objects.order_by("id").values_list("symbol", flat=True)
        ) == ["btc", "eth"]


def test_cmc_requires_existing_environment_key(
    monkeypatch, require_postgresql_and_block_http
):
    monkeypatch.delenv("COINMARKETCAP_API_KEY", raising=False)

    with pytest.raises(SnapshotSourceError, match="COINMARKETCAP_API_KEY"):
        collect_market_snapshot(source="cmc")

    require_postgresql_and_block_http.assert_not_called()
    assert not Snapshot.objects.exists()


def test_success_persists_all_fields_and_fetches_outside_transaction(
    api_get, coingecko_api_response, monkeypatch
):
    solana = dict(coingecko_api_response[0])
    solana.update(
        name="Solana",
        symbol="SoL",
        current_price=60.25,
        price_change_percentage_24h=1.25,
        total_volume=2_000,
        market_cap=6_000,
    )
    dogecoin = dict(coingecko_api_response[0])
    dogecoin.update(
        name="Dogecoin",
        symbol="DOGE",
        current_price=10.0,
        price_change_percentage_24h=-7.5,
        total_volume=500,
        market_cap=1_000,
    )
    api_get.return_value.json.return_value = [*coingecko_api_response, solana, dogecoin]
    requested_top = []
    original_run = CryptoAnalysisService.run

    def run_with_top_recording(self, top):
        requested_top.append(top)
        return original_run(self, top)

    monkeypatch.setattr(CryptoAnalysisService, "run", run_with_top_recording)

    def get_outside_transaction(*args, **kwargs):
        assert not connection.in_atomic_block
        return response

    response = api_get.return_value
    api_get.side_effect = get_outside_transaction
    result = collect_market_snapshot(source="coingecko")

    snapshot = Snapshot.objects.get()
    assert requested_top == [3]
    assert snapshot_prices(snapshot).count() == 4
    assert list(
        snapshot_prices(snapshot)
        .order_by("id")
        .values("name", "symbol", "price", "change_24h", "total_volume", "market_cap")
    ) == [
        {
            "name": "Bitcoin",
            "symbol": "btc",
            "price": 100.0,
            "change_24h": 4.5,
            "total_volume": 1_000.0,
            "market_cap": 10_000.0,
        },
        {
            "name": "Ethereum",
            "symbol": "eth",
            "price": 80.0,
            "change_24h": -2.0,
            "total_volume": 2_000.0,
            "market_cap": 8_000.0,
        },
        {
            "name": "Solana",
            "symbol": "SoL",
            "price": 60.25,
            "change_24h": 1.25,
            "total_volume": 2_000.0,
            "market_cap": 6_000.0,
        },
        {
            "name": "Dogecoin",
            "symbol": "DOGE",
            "price": 10.0,
            "change_24h": -7.5,
            "total_volume": 500.0,
            "market_cap": 1_000.0,
        },
    ]
    assert result == {"snapshot_id": snapshot.pk, "coins_count": 4}
    assert not connection.in_atomic_block


def test_second_run_creates_an_independent_snapshot(api_get):
    collect_market_snapshot(source="coingecko")
    collect_market_snapshot(source="coingecko")

    snapshots = list(Snapshot.objects.order_by("id"))
    assert len(snapshots) == 2
    assert snapshots[0].pk != snapshots[1].pk
    assert [snapshot_prices(snapshot).count() for snapshot in snapshots] == [2, 2]
    assert CoinPrice.objects.count() == 4


def test_provider_failure_creates_no_snapshot(api_get, monkeypatch):
    api_get.side_effect = requests.exceptions.RequestException("Нет соединения")
    monkeypatch.setattr("providers.time.sleep", lambda _: None)

    with pytest.raises(requests.exceptions.RequestException):
        collect_market_snapshot(source="coingecko")

    assert api_get.call_count == 3
    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()


def test_empty_analysis_creates_no_snapshot(api_get):
    api_get.return_value.json.return_value = []

    with pytest.raises(NoDataForAnalysisError, match="Провайдер не вернул монеты"):
        collect_market_snapshot(source="coingecko")

    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()


def test_database_failure_after_coin_insert_rolls_back_entire_snapshot(
    api_get, monkeypatch
):
    original_bulk_create = CoinPrice.objects.bulk_create

    def fail_after_first_insert(coins):
        original_bulk_create(coins[:1])
        raise DatabaseError("Ошибка после записи монеты")

    monkeypatch.setattr(CoinPrice.objects, "bulk_create", fail_after_first_insert)

    with pytest.raises(DatabaseError):
        collect_market_snapshot(source="coingecko")

    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()


def test_duplicate_symbol_with_different_case_rolls_back_all_rows(api_get):
    first = dict(api_get.return_value.json.return_value[0], symbol="BTC")
    second = dict(api_get.return_value.json.return_value[1], symbol="btc")
    api_get.return_value.json.return_value = [first, second]

    with pytest.raises(DatabaseError):
        collect_market_snapshot(source="coingecko")

    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()


@pytest.mark.parametrize(("field", "length"), [("name", 101), ("symbol", 21)])
def test_overlong_coin_field_rolls_back_snapshot(api_get, field, length):
    api_get.return_value.json.return_value[1][field] = "X" * length

    with pytest.raises(DatabaseError):
        collect_market_snapshot(source="coingecko")

    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()
