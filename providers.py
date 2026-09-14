from abc import ABC, abstractmethod

import requests
from models import CryptoAsset


class CryptoDataSource(ABC):
    @abstractmethod
    def get_assets(self) -> list[CryptoAsset]:
        pass


class CoinGeckoProvider(CryptoDataSource):
    URL = (
        "https://api.coingecko.com/api/v3/coins/markets"
        "?vs_currency=usd"
        "&order=market_cap_desc"
        "&per_page=50"
        "&page=1"
    )

    def get_assets(self) -> list[CryptoAsset]:
        response = requests.get(self.URL, timeout=10)
        response.raise_for_status()

        coins = response.json()

        return [
            CryptoAsset(
                name=coin["name"],
                symbol=coin["symbol"],
                change_24h=(
                    coin["price_change_percentage_24h"]
                    if coin["price_change_percentage_24h"] is not None
                    else 0
                ),
                total_volume=coin["total_volume"],
                market_cap=coin["market_cap"],
            )
            for coin in coins
        ]


class CoinMarketCapProvider(CryptoDataSource):
    URL = "https://pro-api.coinmarketcap.com/v1/cryptocurrency/listings/latest"

    def __init__(self, api_key: str):
        self.api_key = api_key

    def get_assets(self) -> list[CryptoAsset]:
        headers = {
            "X-CMC_PRO_API_KEY": self.api_key,
        }

        params = {
            "start": 1,
            "limit": 50,
            "convert": "USD",
        }

        response = requests.get(
            self.URL,
            headers=headers,
            params=params,
            timeout=10,
        )

        response.raise_for_status()

        coins = response.json()["data"]

        return [
            CryptoAsset(
                name=coin["name"],
                symbol=coin["symbol"],
                change_24h=(
                    coin["quote"]["USD"]["percent_change_24h"]
                    if coin["quote"]["USD"]["percent_change_24h"] is not None
                    else 0
                ),
                total_volume=coin["quote"]["USD"]["volume_24h"],
                market_cap=coin["quote"]["USD"]["market_cap"],
            )
            for coin in coins
        ]
