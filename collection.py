from models import CryptoAsset


class CryptoCollection:
    def __init__(self, assets: list[CryptoAsset]):
        self.assets = assets

    @staticmethod
    def _validate_limit(limit):
        if limit < 1:
            raise ValueError("limit должен быть не меньше 1")

    def top_gainers(self, limit=3):
        self._validate_limit(limit)
        return sorted(
            self.assets,
            reverse=True,
        )[:limit]

    def top_losers(self, limit=3):
        self._validate_limit(limit)
        return sorted(
            self.assets,
        )[:limit]

    def highest_volume(self):
        return max(
            self.assets,
            key=lambda asset: asset.total_volume,
        )

    def total_market_cap(self):
        return sum(asset.market_cap for asset in self.assets)
