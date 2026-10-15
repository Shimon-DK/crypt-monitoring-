import time
from abc import ABC, abstractmethod
from functools import wraps

import requests

from models import CryptoAsset


def retry(attempts=3, delay: float = 2, exceptions=(requests.exceptions.RequestException,)):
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


class ProviderUnavailableError(Exception):
    pass


@retry()
def _request_catalog(url, **kwargs):
    response = requests.get(url, timeout=10, **kwargs)
    try:
        response.raise_for_status()
        return response.json()
    finally:
        response.close()


def _load_catalog(url, **kwargs):
    try:
        return _request_catalog(url, **kwargs)
    except (requests.exceptions.RequestException, ValueError) as exc:
        raise ProviderUnavailableError("Не удалось получить каталог монет") from exc


def _catalog_contains_symbol(coins, symbol):
    if not isinstance(coins, list):
        raise ProviderUnavailableError("Некорректный каталог монет")
    found = False
    for coin in coins:
        if not isinstance(coin, dict):
            raise ProviderUnavailableError("Некорректная запись каталога монет")
        coin_symbol = coin.get("symbol")
        if not isinstance(coin_symbol, str) or not coin_symbol.strip():
            raise ProviderUnavailableError("Некорректный symbol в каталоге монет")
        # Проверяем всю страницу: совпадение не должно скрыть повреждённые записи.
        if coin_symbol.strip().upper() == symbol:
            found = True
    return found


class CryptoDataSource(ABC):
    retry_requests = True

    def get_assets(self) -> list[CryptoAsset]:
        """Получает монеты с локальными повторами или одной попыткой запроса."""
        if self.retry_requests:
            return self._get_assets_with_retry()
        return self._get_assets()

    @retry()
    def _get_assets_with_retry(self) -> list[CryptoAsset]:
        return self._get_assets()

    @abstractmethod
    def _get_assets(self) -> list[CryptoAsset]:
        pass

    @abstractmethod
    def symbol_exists(self, symbol: str) -> bool:
        pass


class CoinGeckoProvider(CryptoDataSource):
    CATALOG_URL = "https://api.coingecko.com/api/v3/coins/list"
    URL = (
        "https://api.coingecko.com/api/v3/coins/markets"
        "?vs_currency=usd"
        "&order=market_cap_desc"
        "&per_page=50"
        "&page=1"
    )

    def __init__(self, api_key: str | None = None, *, retry_requests=True):
        self.api_key = api_key
        self.retry_requests = retry_requests

    def symbol_exists(self, symbol: str) -> bool:
        headers = {"x-cg-demo-api-key": self.api_key} if self.api_key else {}
        coins = _load_catalog(self.CATALOG_URL, headers=headers)
        return _catalog_contains_symbol(coins, symbol.strip().upper())

    def _get_assets(self) -> list[CryptoAsset]:
        response = requests.get(self.URL, timeout=(3, 10))
        response.raise_for_status()

        coins = response.json()

        return [
            CryptoAsset(
                name=coin["name"],
                symbol=coin["symbol"],
                change_24h=coin["price_change_percentage_24h"],
                total_volume=coin["total_volume"],
                market_cap=coin["market_cap"],
                price=coin["current_price"],
            )
            for coin in coins
            if coin["price_change_percentage_24h"] is not None
        ]


class CoinMarketCapProvider(CryptoDataSource):
    URL = "https://pro-api.coinmarketcap.com/v1/cryptocurrency/listings/latest"
    CATALOG_URL = "https://pro-api.coinmarketcap.com/v1/cryptocurrency/map"
    CATALOG_PAGE_SIZE = 5000

    def __init__(self, api_key: str, *, retry_requests=True):
        self.api_key = api_key
        self.retry_requests = retry_requests

    def symbol_exists(self, symbol: str) -> bool:
        symbol = symbol.strip().upper()
        start = 1
        while True:
            payload = _load_catalog(
                self.CATALOG_URL,
                headers={"X-CMC_PRO_API_KEY": self.api_key},
                params={
                    "start": start,
                    "limit": self.CATALOG_PAGE_SIZE,
                    "listing_status": "active",
                    "sort": "id",
                },
            )
            if not isinstance(payload, dict):
                raise ProviderUnavailableError("Некорректный ответ CoinMarketCap")
            status = payload.get("status")
            if (
                not isinstance(status, dict)
                or type(status.get("error_code")) is not int
                or status["error_code"] != 0
            ):
                raise ProviderUnavailableError("Ошибка API CoinMarketCap")
            coins = payload.get("data")
            if not isinstance(coins, list):
                raise ProviderUnavailableError("Некорректный каталог монет")
            if _catalog_contains_symbol(coins, symbol):
                return True
            if len(coins) < self.CATALOG_PAGE_SIZE:
                return False
            start += len(coins)

    def _get_assets(self) -> list[CryptoAsset]:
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
            timeout=(3, 10),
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
                price=coin["quote"]["USD"]["price"],
            )
            for coin in coins
            if coin["quote"]["USD"]["percent_change_24h"] is not None
        ]
