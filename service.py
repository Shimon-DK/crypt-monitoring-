from datetime import datetime
from typing import TypedDict

from collection import CryptoCollection
from models import CryptoAsset
from providers import CryptoDataSource


class AssetChange(TypedDict):
    name: str
    symbol: str
    change_24h: float


class CoinResult(AssetChange):
    total_volume: float
    market_cap: float
    price: float


class HighestVolume(TypedDict):
    name: str
    symbol: str
    volume_usd: float


class AnalysisResult(TypedDict):
    generated_at: str
    coins: list[CoinResult]
    total_coins_analyzed: int
    total_market_cap_usd: float
    top_gainers: list[AssetChange]
    top_losers: list[AssetChange]
    highest_volume: HighestVolume


class NoDataForAnalysisError(Exception):
    """Raised when the provider returns no assets to analyze."""


class CryptoAnalysisService:
    def __init__(self, provider: CryptoDataSource) -> None:
        self.provider = provider

    def run(self, top: int) -> AnalysisResult:
        assets = self.provider.get_assets()
        if not assets:
            raise NoDataForAnalysisError("Провайдер не вернул монеты для анализа")

        collection = CryptoCollection(assets)
        gainers = collection.top_gainers(top)
        losers = collection.top_losers(top)
        highest_volume = collection.highest_volume()

        def change_result(asset: CryptoAsset) -> AssetChange:
            return {
                "name": asset.name,
                "symbol": asset.symbol,
                "change_24h": asset.change_24h,
            }

        return {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "coins": [
                {
                    "name": asset.name,
                    "symbol": asset.symbol,
                    "change_24h": asset.change_24h,
                    "total_volume": asset.total_volume,
                    "market_cap": asset.market_cap,
                    "price": asset.price,
                }
                for asset in assets
            ],
            "total_coins_analyzed": len(assets),
            "total_market_cap_usd": collection.total_market_cap(),
            "top_gainers": [change_result(asset) for asset in gainers],
            "top_losers": [change_result(asset) for asset in losers],
            "highest_volume": {
                "name": highest_volume.name,
                "symbol": highest_volume.symbol,
                "volume_usd": highest_volume.total_volume,
            },
        }
