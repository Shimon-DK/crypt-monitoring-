from unittest.mock import Mock

import pytest
import requests

import providers
from providers import CoinGeckoProvider, CoinMarketCapProvider, CryptoDataSource


@pytest.fixture(params=["coingecko", "coinmarketcap"])
def catalog_provider(request, monkeypatch):
    provider: CryptoDataSource
    if request.param == "coingecko":
        provider = CoinGeckoProvider()

        def coingecko_payload(coins):
            return coins

        payload = coingecko_payload
    else:
        provider = CoinMarketCapProvider("test-api-key")

        def coinmarketcap_payload(coins):
            return {"data": coins, "status": {"error_code": 0}}

        payload = coinmarketcap_payload

    response = Mock()
    response.json.return_value = payload(
        [
            {"id": 1, "symbol": "btc", "name": "Bitcoin"},
            {"id": 2, "symbol": "FRESH", "name": "FreshCoin"},
        ]
    )
    http_get = Mock(return_value=response)
    monkeypatch.setattr("providers.requests.get", http_get)
    monkeypatch.setattr("providers.time.sleep", lambda _: None)
    return provider, http_get, response, payload


@pytest.mark.parametrize("symbol", ["BTC", "btc", " bTc ", "FRESH"])
def test_symbol_exists_checks_catalog_without_market_fields(catalog_provider, symbol):
    provider, http_get, response, _ = catalog_provider

    assert provider.symbol_exists(symbol) is True
    assert "markets" not in http_get.call_args.args[0]
    assert "listings" not in http_get.call_args.args[0]
    assert http_get.call_args.kwargs["timeout"] == 10
    response.raise_for_status.assert_called_once_with()
    response.close.assert_called_once_with()


@pytest.mark.parametrize("coins", [[], [{"symbol": "WBTC"}]])
def test_unknown_symbol_returns_false_after_successful_catalog(catalog_provider, coins):
    provider, _, response, payload = catalog_provider
    response.json.return_value = payload(coins)

    assert provider.symbol_exists("BTC") is False


@pytest.mark.parametrize("error_type", [requests.Timeout, requests.ConnectionError])
def test_network_failure_is_not_unknown_symbol(catalog_provider, error_type):
    provider, http_get, _, _ = catalog_provider
    http_get.side_effect = error_type("simulated network failure")

    with pytest.raises(providers.ProviderUnavailableError):
        provider.symbol_exists("BTC")

    assert http_get.call_count == 3


@pytest.mark.parametrize("status_code", [401, 429, 500])
def test_http_failure_is_not_unknown_symbol(catalog_provider, status_code):
    provider, _, response, _ = catalog_provider
    response.raise_for_status.side_effect = requests.HTTPError(
        f"simulated HTTP {status_code}"
    )

    with pytest.raises(providers.ProviderUnavailableError):
        provider.symbol_exists("BTC")

    response.json.assert_not_called()
    assert response.close.call_count == 3


@pytest.mark.parametrize(
    "coins",
    [
        None,
        {},
        "BTC",
        [None],
        [{}],
        [{"symbol": None}],
        [{"symbol": 1}],
        [{"symbol": ""}],
        [{"symbol": "   "}],
        [{"symbol": "BTC"}, {}],
    ],
)
def test_malformed_catalog_never_returns_false_or_partial_match(
    catalog_provider, coins
):
    provider, _, response, payload = catalog_provider
    response.json.return_value = payload(coins)

    with pytest.raises(providers.ProviderUnavailableError):
        provider.symbol_exists("BTC")


def test_invalid_json_is_provider_failure(catalog_provider):
    provider, _, response, _ = catalog_provider
    response.json.side_effect = ValueError("invalid JSON")

    with pytest.raises(providers.ProviderUnavailableError):
        provider.symbol_exists("BTC")

    response.close.assert_called_once_with()


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        {"data": []},
        {"data": [], "status": None},
        {"data": [], "status": {}},
        {"data": [], "status": {"error_code": "0"}},
        {"data": [], "status": {"error_code": False}},
        {"data": [], "status": {"error_code": 1001}},
    ],
)
def test_coinmarketcap_rejects_invalid_envelope_or_api_error(monkeypatch, payload):
    response = Mock()
    response.json.return_value = payload
    monkeypatch.setattr("providers.requests.get", Mock(return_value=response))

    with pytest.raises(providers.ProviderUnavailableError):
        CoinMarketCapProvider("test-api-key").symbol_exists("BTC")


@pytest.mark.parametrize("symbol, expected", [("BTC", True), ("UNKNOWN", False)])
def test_coinmarketcap_checks_beyond_first_catalog_page(monkeypatch, symbol, expected):
    first = Mock()
    first.json.return_value = {
        "data": [{"symbol": f"C{index}"} for index in range(5000)],
        "status": {"error_code": 0},
    }
    second = Mock()
    second.json.return_value = {
        "data": [{"symbol": "BTC"}],
        "status": {"error_code": 0},
    }
    http_get = Mock(side_effect=[first, second])
    monkeypatch.setattr("providers.requests.get", http_get)

    assert CoinMarketCapProvider("test-api-key").symbol_exists(symbol) is expected
    starts = [call.kwargs["params"]["start"] for call in http_get.call_args_list]
    assert starts == [1, 5001]
    for call in http_get.call_args_list:
        assert call.args[0] == "https://pro-api.coinmarketcap.com/v1/cryptocurrency/map"
        assert call.kwargs["params"]["limit"] == 5000
        assert call.kwargs["params"]["listing_status"] == "active"
        assert call.kwargs["params"]["sort"] == "id"
        assert call.kwargs["headers"]["X-CMC_PRO_API_KEY"] == "test-api-key"


def test_coinmarketcap_later_page_failure_is_not_unknown(monkeypatch):
    first = Mock()
    first.json.return_value = {
        "data": [{"symbol": f"C{index}"} for index in range(5000)],
        "status": {"error_code": 0},
    }
    http_get = Mock(
        side_effect=[first, requests.Timeout(), requests.Timeout(), requests.Timeout()]
    )
    monkeypatch.setattr("providers.requests.get", http_get)
    monkeypatch.setattr("providers.time.sleep", lambda _: None)

    with pytest.raises(providers.ProviderUnavailableError):
        CoinMarketCapProvider("test-api-key").symbol_exists("UNKNOWN")


def test_coingecko_catalog_can_use_demo_key(monkeypatch):
    response = Mock()
    response.json.return_value = [{"symbol": "btc"}]
    http_get = Mock(return_value=response)
    monkeypatch.setattr("providers.requests.get", http_get)

    assert CoinGeckoProvider(api_key="test-demo-key").symbol_exists("BTC") is True
    http_get.assert_called_once_with(
        "https://api.coingecko.com/api/v3/coins/list",
        headers={"x-cg-demo-api-key": "test-demo-key"},
        timeout=10,
    )


def test_symbol_exists_is_not_limited_to_fifty_coins(catalog_provider):
    provider, _, response, payload = catalog_provider
    coins = [{"symbol": f"C{index}"} for index in range(50)]
    response.json.return_value = payload([*coins, {"symbol": "BTC"}])

    assert provider.symbol_exists("BTC") is True
