from unittest.mock import Mock, patch

import pytest
import requests

from models import CryptoAsset
from providers import CoinGeckoProvider, CoinMarketCapProvider


def create_response(payload):
    response = Mock()
    response.json.return_value = payload
    return response


def test_coingecko_get_assets_converts_api_response(coingecko_api_response):
    response = create_response(coingecko_api_response)

    with patch("providers.requests.get", return_value=response) as mock_get:
        assets = CoinGeckoProvider().get_assets()

    mock_get.assert_called_once_with(CoinGeckoProvider.URL, timeout=(3, 10))
    response.raise_for_status.assert_called_once_with()
    response.json.assert_called_once_with()
    assert assets == [
        CryptoAsset("Bitcoin", "btc", 4.5, 1_000, 10_000, 100.0),
        CryptoAsset("Ethereum", "eth", -2.0, 2_000, 8_000, 80.0),
    ]
    assert all(isinstance(asset, CryptoAsset) for asset in assets)
    assert "fresh" not in {asset.symbol for asset in assets}


def test_coingecko_get_assets_returns_empty_list():
    response = create_response([])

    with patch("providers.requests.get", return_value=response):
        assets = CoinGeckoProvider().get_assets()

    assert assets == []


def test_coinmarketcap_get_assets_converts_api_response(
    coinmarketcap_api_response,
):
    response = create_response(coinmarketcap_api_response)
    api_key = "test-api-key"

    with patch("providers.requests.get", return_value=response) as mock_get:
        assets = CoinMarketCapProvider(api_key).get_assets()

    mock_get.assert_called_once_with(
        CoinMarketCapProvider.URL,
        headers={"X-CMC_PRO_API_KEY": api_key},
        params={"start": 1, "limit": 50, "convert": "USD"},
        timeout=(3, 10),
    )
    response.raise_for_status.assert_called_once_with()
    response.json.assert_called_once_with()
    assert assets == [
        CryptoAsset("Bitcoin", "BTC", 4.5, 1_000, 10_000, 100.0),
        CryptoAsset("Ethereum", "ETH", -2.0, 2_000, 8_000, 80.0),
    ]
    assert all(isinstance(asset, CryptoAsset) for asset in assets)
    assert "FRESH" not in {asset.symbol for asset in assets}


def test_coinmarketcap_get_assets_returns_empty_list():
    response = create_response({"data": []})

    with patch("providers.requests.get", return_value=response):
        assets = CoinMarketCapProvider("test-api-key").get_assets()

    assert assets == []


def test_provider_retries_request_exception_and_reraises():
    request_error = requests.exceptions.RequestException("API unavailable")

    with (
        patch("providers.requests.get", side_effect=request_error) as mock_get,
        patch("providers.time.sleep") as mock_sleep,
        pytest.raises(requests.exceptions.RequestException) as raised,
    ):
        CoinGeckoProvider().get_assets()

    assert raised.value is request_error
    assert mock_get.call_count == 3
    assert mock_sleep.call_count == 2


def test_coinmarketcap_get_assets_raises_key_error_for_changed_schema():
    response = create_response(
        {
            "data": [
                {
                    "name": "Bitcoin",
                    "symbol": "BTC",
                }
            ]
        }
    )

    with (
        patch("providers.requests.get", return_value=response) as mock_get,
        pytest.raises(KeyError, match="quote"),
    ):
        CoinMarketCapProvider("test-api-key").get_assets()

    mock_get.assert_called_once()
