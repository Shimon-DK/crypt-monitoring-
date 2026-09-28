from datetime import datetime
from unittest.mock import Mock

import pytest
import requests

from providers import CryptoDataSource
from service import CryptoAnalysisService, NoDataForAnalysisError


@pytest.fixture
def service_dependencies():
    provider = Mock(spec=CryptoDataSource)
    service = CryptoAnalysisService(provider=provider)
    return service, provider


def test_service_returns_complete_results(assets, service_dependencies):
    service, provider = service_dependencies
    provider.get_assets.return_value = assets

    results = service.run(top=2)

    provider.get_assets.assert_called_once_with()
    datetime.strptime(results["generated_at"], "%Y-%m-%d %H:%M:%S")
    assert results["coins"] == [
        {
            "name": asset.name,
            "symbol": asset.symbol,
            "change_24h": asset.change_24h,
            "total_volume": asset.total_volume,
            "market_cap": asset.market_cap,
            "price": asset.price,
        }
        for asset in assets
    ]
    assert results["total_coins_analyzed"] == 4
    assert results["total_market_cap_usd"] == 25_000
    assert results["top_gainers"] == [
        {"name": "Bitcoin", "symbol": "BTC", "change_24h": 5.5},
        {"name": "Solana", "symbol": "SOL", "change_24h": 1.25},
    ]
    assert results["top_losers"] == [
        {"name": "Dogecoin", "symbol": "DOGE", "change_24h": -7.5},
        {"name": "Ethereum", "symbol": "ETH", "change_24h": -2.0},
    ]
    assert results["highest_volume"] == {
        "name": "Ethereum",
        "symbol": "ETH",
        "volume_usd": 3_000,
    }


def test_service_raises_when_provider_returns_no_assets(service_dependencies):
    service, provider = service_dependencies
    provider.get_assets.return_value = []

    with pytest.raises(NoDataForAnalysisError):
        service.run(top=3)

    provider.get_assets.assert_called_once_with()


def test_service_propagates_provider_request_exception(service_dependencies):
    service, provider = service_dependencies
    request_error = requests.exceptions.RequestException("API unavailable")
    provider.get_assets.side_effect = request_error

    with pytest.raises(requests.exceptions.RequestException) as raised:
        service.run(top=3)

    assert raised.value is request_error
    provider.get_assets.assert_called_once_with()
