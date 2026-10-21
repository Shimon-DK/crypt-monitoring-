import json
from unittest.mock import Mock

import pytest
import requests
from django.db import DatabaseError, connection

from crypto.models import CoinPrice, Snapshot
from crypto.snapshot_service import SnapshotSourceError, collect_market_snapshot
from crypto.tasks import collect_snapshot
from service import CryptoAnalysisService, NoDataForAnalysisError

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("snapshot_lease"),
]


@pytest.fixture(autouse=True)
def require_postgresql():
    assert connection.vendor == "postgresql"


@pytest.fixture(params=["service", "task"])
def collect(request):
    def execute(**kwargs):
        if request.param == "service":
            return collect_market_snapshot(**kwargs)
        return collect_snapshot.apply(kwargs=kwargs, throw=True).get()

    return execute


@pytest.fixture
def provider_assets(monkeypatch, assets):
    fetch = Mock(return_value=assets)
    for provider in ("CoinGeckoProvider", "CoinMarketCapProvider"):
        monkeypatch.setattr(f"crypto.snapshot_service.{provider}.get_assets", fetch)
    monkeypatch.setenv("COINMARKETCAP_API_KEY", "test-cmc-key")
    return fetch


@pytest.fixture
def analysis_calls(monkeypatch):
    original_run = CryptoAnalysisService.run
    selected_providers = []

    def record_analysis(self, top):
        assert not connection.in_atomic_block
        selected_providers.append((type(self.provider).__name__, top))
        return original_run(self, top)

    monkeypatch.setattr(CryptoAnalysisService, "run", record_analysis)
    return selected_providers


@pytest.mark.parametrize("source", ["cmc", "coingecko"])
@pytest.mark.parametrize("top", [1, 3, 10])
def test_collection_persists_all_coins_and_returns_json(
    collect, provider_assets, assets, analysis_calls, source, top
):
    result = collect(source=source, top=top)

    snapshot = Snapshot.objects.get()
    assert result == {"snapshot_id": snapshot.pk, "coins_count": len(assets)}
    assert json.loads(json.dumps(result, allow_nan=False)) == result
    assert type(result["snapshot_id"]) is int
    expected_provider = (
        "CoinMarketCapProvider" if source == "cmc" else "CoinGeckoProvider"
    )
    assert analysis_calls == [(expected_provider, top)]
    provider_assets.assert_called_once_with()
    assert list(
        CoinPrice.objects.order_by("id").values(
            "snapshot_id",
            "name",
            "symbol",
            "price",
            "change_24h",
            "total_volume",
            "market_cap",
        )
    ) == [
        {
            "snapshot_id": snapshot.pk,
            "name": asset.name,
            "symbol": asset.symbol,
            "price": asset.price,
            "change_24h": asset.change_24h,
            "total_volume": asset.total_volume,
            "market_cap": asset.market_cap,
        }
        for asset in assets
    ]


def test_default_source_and_top_are_preserved(collect, provider_assets, analysis_calls):
    collect()

    assert analysis_calls == [("CoinMarketCapProvider", 3)]


@pytest.mark.parametrize("top", [0, -1])
def test_invalid_top_preserves_analysis_validation(collect, provider_assets, top):
    with pytest.raises(ValueError, match="limit должен быть не меньше 1"):
        collect(source="coingecko", top=top)

    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()


@pytest.mark.parametrize("failure", ["empty", "network"])
def test_provider_failure_creates_no_rows(collect, provider_assets, failure):
    expected_error: type[Exception]
    if failure == "empty":
        provider_assets.return_value = []
        expected_error = NoDataForAnalysisError
    else:
        provider_assets.side_effect = requests.exceptions.RequestException("Нет связи")
        expected_error = requests.exceptions.RequestException

    with pytest.raises(expected_error):
        collect(source="coingecko")

    provider_assets.assert_called_once_with()
    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()


def test_partial_insert_failure_rolls_back_all_rows(
    collect, provider_assets, monkeypatch
):
    original_bulk_create = CoinPrice.objects.bulk_create

    def fail_after_first_insert(coins):
        original_bulk_create(coins[:1])
        raise DatabaseError("Ошибка после первой записи")

    monkeypatch.setattr(CoinPrice.objects, "bulk_create", fail_after_first_insert)

    with pytest.raises(DatabaseError):
        collect(source="coingecko")

    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()


def test_case_insensitive_duplicate_rolls_back_snapshot(
    collect, provider_assets, asset_factory
):
    provider_assets.return_value = [
        asset_factory(symbol="BTC"),
        asset_factory(symbol="btc"),
    ]

    with pytest.raises(DatabaseError):
        collect(source="coingecko")

    assert not Snapshot.objects.exists()
    assert not CoinPrice.objects.exists()


@pytest.mark.parametrize("source", ["invalid", "coinmarketcap"])
def test_invalid_source_has_no_fallback(collect, provider_assets, source):
    with pytest.raises(SnapshotSourceError, match="source должен быть"):
        collect(source=source)

    provider_assets.assert_not_called()
    assert not Snapshot.objects.exists()


def test_missing_cmc_key_creates_no_snapshot(collect, provider_assets, monkeypatch):
    monkeypatch.delenv("COINMARKETCAP_API_KEY", raising=False)

    with pytest.raises(SnapshotSourceError, match="COINMARKETCAP_API_KEY"):
        collect()

    provider_assets.assert_not_called()
    assert not Snapshot.objects.exists()


def test_repeated_calls_create_independent_snapshots(collect, provider_assets, assets):
    first = collect(source="coingecko")
    second = collect(source="coingecko")

    assert first["snapshot_id"] != second["snapshot_id"]
    assert Snapshot.objects.count() == 2
    assert CoinPrice.objects.count() == 2 * len(assets)
