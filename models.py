from dataclasses import dataclass


@dataclass
class CryptoAsset:
    name: str
    symbol: str
    change_24h: float
    total_volume: float
    market_cap: float
    price: float

    def __post_init__(self):
        for field_name in ("name", "symbol"):
            value = getattr(self, field_name)
            if not isinstance(value, str):
                raise TypeError(f"{field_name} должен быть строкой")
            if not value.strip():
                raise ValueError(f"{field_name} не может быть пустым")

        for field_name in ("change_24h", "total_volume", "market_cap", "price"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"{field_name} должен быть числом")

        for field_name in ("total_volume", "market_cap", "price"):
            if getattr(self, field_name) < 0:
                raise ValueError(f"{field_name} не может быть отрицательным")

    def __lt__(self, other):
        return self.change_24h < other.change_24h

    def __gt__(self, other):
        return self.change_24h > other.change_24h

    def __str__(self):
        return f"{self.name} ({self.symbol}): " f"{self.change_24h:.2f}%"
