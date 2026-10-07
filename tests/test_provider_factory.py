import pytest

from provider_factory import create_exchange_provider, create_provider
from providers import CoinGeckoProvider, CoinMarketCapProvider


@pytest.mark.parametrize(
    "source, provider_class",
    [
        ("coingecko", CoinGeckoProvider),
        ("coinmarketcap", CoinMarketCapProvider),
        ("cmc", CoinMarketCapProvider),
        (" CoinMarketCap ", CoinMarketCapProvider),
    ],
)
def test_factory_selects_existing_provider(
    source, provider_class: type[CoinGeckoProvider] | type[CoinMarketCapProvider]
):
    provider = create_provider(source, api_key="test-api-key")

    assert isinstance(provider, provider_class)
    assert provider.api_key == "test-api-key"


@pytest.mark.parametrize("source", ["unknown", "", "   ", None])
def test_unknown_provider_is_rejected(source):
    with pytest.raises(ValueError, match="Provider"):
        create_provider(source, api_key="test-api-key")


@pytest.mark.parametrize("api_key", [None, "", "   "])
def test_cmc_factory_requires_api_key(api_key):
    with pytest.raises(ValueError, match="COINMARKETCAP_API_KEY"):
        create_provider("cmc", api_key=api_key)


def test_coingecko_factory_preserves_keyless_construction():
    provider = create_provider("coingecko")

    assert isinstance(provider, CoinGeckoProvider)
    assert provider.api_key is None


@pytest.mark.parametrize(
    "source, provider_class, key_name",
    [
        ("coingecko", CoinGeckoProvider, "COINGECKO_API_KEY"),
        ("coinmarketcap", CoinMarketCapProvider, "COINMARKETCAP_API_KEY"),
        ("cmc", CoinMarketCapProvider, "COINMARKETCAP_API_KEY"),
    ],
)
def test_exchange_factory_uses_django_settings(
    settings,
    monkeypatch,
    source,
    provider_class: type[CoinGeckoProvider] | type[CoinMarketCapProvider],
    key_name,
):
    settings.EXCHANGE_PROVIDER = source
    settings.COINMARKETCAP_API_KEY = "test-cmc-key"
    settings.COINGECKO_API_KEY = "test-demo-key"
    monkeypatch.setenv("EXCHANGE_PROVIDER", "unknown")
    monkeypatch.setenv(key_name, "ignored-environment-key")

    provider = create_exchange_provider()

    assert isinstance(provider, provider_class)
    assert provider.api_key == getattr(settings, key_name)


def test_exchange_factory_rejects_unknown_django_setting(settings):
    settings.EXCHANGE_PROVIDER = "unknown"

    with pytest.raises(ValueError, match="Provider"):
        create_exchange_provider()
