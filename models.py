from dataclasses import dataclass


@dataclass
class CryptoAsset:
    name: str
    symbol: str
    change_24h: float
    total_volume: float
    market_cap: float

    def __lt__(self, other):
        return self.change_24h < other.change_24h

    def __gt__(self, other):
        return self.change_24h > other.change_24h

    def __str__(self):
        return f"{self.name} ({self.symbol}): " f"{self.change_24h:.2f}%"
