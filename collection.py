from collections.abc import Iterator
from typing import SupportsIndex, overload

from models import CryptoAsset


class CryptoCollection:
    def __init__(self, assets: list[CryptoAsset]) -> None:
        self.assets = assets

    def __iter__(self) -> Iterator[CryptoAsset]:
        return iter(self.assets)

    @overload
    def __getitem__(self, key: SupportsIndex | str) -> CryptoAsset: ...

    @overload
    def __getitem__(self, key: slice) -> list[CryptoAsset]: ...

    def __getitem__(
        self, key: SupportsIndex | str | slice
    ) -> CryptoAsset | list[CryptoAsset]:
        if isinstance(key, str):
            for asset in self.assets:
                if asset.symbol == key:
                    return asset
            raise KeyError(key)

        return self.assets[key]

    @staticmethod
    def _validate_limit(limit: int) -> None:
        if limit < 1:
            raise ValueError("limit должен быть не меньше 1")

    def top_gainers(self, limit: int = 3) -> list[CryptoAsset]:
        self._validate_limit(limit)
        return sorted(
            self.assets,
            reverse=True,
        )[:limit]

    def top_losers(self, limit: int = 3) -> list[CryptoAsset]:
        self._validate_limit(limit)
        return sorted(
            self.assets,
        )[:limit]

    def highest_volume(self) -> CryptoAsset:
        return max(
            self.assets,
            key=lambda asset: asset.total_volume,
        )

    def total_market_cap(self) -> float:
        return sum(asset.market_cap for asset in self.assets)
