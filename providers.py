import time
from abc import ABC, abstractmethod
from functools import wraps

import requests

from models import CryptoAsset


def retry(attempts=3, delay=2, exceptions=(requests.exceptions.RequestException,)):
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            for attempt in range(attempts):
                try:
                    return func(*args, **kwargs)
                except exceptions:
                    if attempt == attempts - 1:
                        raise
                    time.sleep(delay)

        return wrapper

    return decorator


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

    @retry(
        attempts=3,
        delay=2,
        exceptions=(requests.exceptions.RequestException,),
    )
    def get_assets(self) -> list[CryptoAsset]:
        response = requests.get(self.URL, timeout=10)
        response.raise_for_status()

        coins = response.json()

        return [
            CryptoAsset(
                name=coin["name"],
                symbol=coin["symbol"],
                change_24h=coin["price_change_percentage_24h"],
                total_volume=coin["total_volume"],
                market_cap=coin["market_cap"],
            )
            for coin in coins
            if coin["price_change_percentage_24h"] is not None
        ]


class CoinMarketCapProvider(CryptoDataSource):
    URL = "https://pro-api.coinmarketcap.com/v1/cryptocurrency/listings/latest"

    def __init__(self, api_key: str):
        self.api_key = api_key

    @retry(
        attempts=3,
        delay=2,
        exceptions=(requests.exceptions.RequestException,),
    )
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
                change_24h=coin["quote"]["USD"]["percent_change_24h"],
                total_volume=coin["quote"]["USD"]["volume_24h"],
                market_cap=coin["quote"]["USD"]["market_cap"],
            )
            for coin in coins
            if coin["quote"]["USD"]["percent_change_24h"] is not None
        ]
