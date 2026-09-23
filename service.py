from datetime import datetime

from collection import CryptoCollection
from providers import CryptoDataSource


class NoDataForAnalysisError(Exception):
    """Raised when the provider returns no assets to analyze."""


class CryptoAnalysisService:
    def __init__(self, provider: CryptoDataSource):
        self.provider = provider

    def run(self, top: int) -> dict:
        assets = self.provider.get_assets()
        if not assets:
            raise NoDataForAnalysisError(
                "Провайдер не вернул монеты для анализа"
            )

        collection = CryptoCollection(assets)
        gainers = collection.top_gainers(top)
        losers = collection.top_losers(top)
        highest_volume = collection.highest_volume()

        def change_result(asset):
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
