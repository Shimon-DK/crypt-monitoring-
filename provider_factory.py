from providers import CoinGeckoProvider, CoinMarketCapProvider, CryptoDataSource


def normalize_provider_name(source: str) -> str:
    if not isinstance(source, str):
        raise ValueError("Provider должен быть coingecko или coinmarketcap")
    source = source.strip().lower()
    if source == "cmc":
        source = "coinmarketcap"
    if source not in {"coingecko", "coinmarketcap"}:
        raise ValueError("Provider должен быть coingecko или coinmarketcap")
    return source


def create_provider(source: str, *, api_key: str | None = None) -> CryptoDataSource:
    source = normalize_provider_name(source)
    if source == "coingecko":
        return CoinGeckoProvider(api_key=api_key)
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError("COINMARKETCAP_API_KEY не настроен")
    return CoinMarketCapProvider(api_key)


def create_exchange_provider() -> CryptoDataSource:
    from django.conf import settings

    source = normalize_provider_name(settings.EXCHANGE_PROVIDER)
    key_setting = {
        "coingecko": "COINGECKO_API_KEY",
        "coinmarketcap": "COINMARKETCAP_API_KEY",
    }[source]
    return create_provider(source, api_key=getattr(settings, key_setting, None))
