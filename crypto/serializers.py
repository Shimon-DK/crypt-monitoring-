from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from math import inf, isfinite, nextafter

from rest_framework import serializers

from collection import CryptoCollection

from .models import CoinPrice, Snapshot
from .snapshot_service import SNAPSHOT_SOURCES

_PRICE_FILTER_ERRORS = {
    "invalid": "Введите конечное число.",
    "min_value": "Значение должно быть не меньше 0.",
    "max_string_length": "Число записано слишком длинной строкой.",
    "overflow": "Число выходит за допустимый диапазон.",
    "null": "Значение не может быть null.",
}


class _PriceBoundaryField(serializers.FloatField):
    def to_internal_value(self, data):
        if isinstance(data, str) and len(data) > self.MAX_STRING_LENGTH:
            self.fail("max_string_length")
        try:
            value = Decimal(str(data))
        except (InvalidOperation, ValueError):
            self.fail("invalid")
        if not value.is_finite():
            self.fail("invalid")
        if value < 0:
            self.fail("min_value")
        if not isfinite(float(value)):
            self.fail("invalid")
        return value


class CoinPriceFilterSerializer(serializers.Serializer):
    min_price = _PriceBoundaryField(
        required=False, min_value=0, error_messages=_PRICE_FILTER_ERRORS
    )
    max_price = _PriceBoundaryField(
        required=False, min_value=0, error_messages=_PRICE_FILTER_ERRORS
    )

    def to_internal_value(self, data):
        if hasattr(data, "getlist"):
            repeated = {
                name: ["Параметр должен быть передан только один раз."]
                for name in self.fields
                if len(data.getlist(name)) > 1
            }
            if repeated:
                raise serializers.ValidationError(repeated)
            # Преобразуем параметры в словарь, чтобы DRF проверял пустые значения.
            data = {name: data[name] for name in self.fields if name in data}
        return super().to_internal_value(data)

    def validate(self, attrs):
        min_price = attrs.get("min_price")
        max_price = attrs.get("max_price")
        if min_price is not None and max_price is not None and min_price > max_price:
            raise serializers.ValidationError(
                {"max_price": "Значение max_price должно быть не меньше min_price."}
            )
        # Сдвиг к соседнему float сохраняет границы при сравнении с FloatField в БД.
        bounds = {}
        for name, value in attrs.items():
            bound = float(value)
            stored_value = Decimal.from_float(bound)
            if name == "min_price" and stored_value < value:
                bound = nextafter(bound, inf)
            elif name == "max_price" and stored_value > value:
                bound = nextafter(bound, -inf)
            bounds[name] = bound
        return bounds


class CoinPriceSerializer(serializers.ModelSerializer):
    class Meta:
        model = CoinPrice
        fields = (
            "id",
            "name",
            "symbol",
            "price",
            "change_24h",
            "total_volume",
            "market_cap",
        )


class CoinHistorySerializer(serializers.ModelSerializer):
    created_at = serializers.DateTimeField(source="snapshot.created_at", read_only=True)

    class Meta:
        model = CoinPrice
        fields = (
            "id",
            "snapshot",
            "created_at",
            "name",
            "symbol",
            "price",
            "change_24h",
            "total_volume",
            "market_cap",
        )


class SnapshotListSerializer(serializers.ModelSerializer):
    class Meta:
        model = Snapshot
        fields = ("id", "created_at")


class SnapshotDetailSerializer(serializers.ModelSerializer):
    prices = CoinPriceSerializer(many=True, read_only=True)

    class Meta:
        model = Snapshot
        fields = ("id", "created_at", "prices")


class WatchlistItemSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    # Исходный тип и пробелы сохраняются для проверки symbol в сервисе.
    symbol = serializers.JSONField(allow_null=True)


class MarketStatsSerializer(serializers.Serializer):
    min_price = serializers.FloatField(read_only=True, allow_null=True)
    max_price = serializers.FloatField(read_only=True, allow_null=True)
    avg_price = serializers.FloatField(read_only=True, allow_null=True)
    total_market_cap = serializers.FloatField(read_only=True, allow_null=True)


class SnapshotTaskRequestSerializer(serializers.Serializer):
    default_error_messages = {
        "invalid": "Передайте JSON-объект с параметрами source и top.",
        "null": "Передайте JSON-объект с параметрами source и top.",
    }
    source = serializers.ChoiceField(
        choices=SNAPSHOT_SOURCES,
        default="cmc",
        error_messages={
            "invalid_choice": "source должен быть coingecko или cmc.",
            "null": "source не может быть null.",
        },
    )
    top = serializers.IntegerField(
        default=3,
        error_messages={
            "invalid": "top должен быть целым числом.",
            "null": "top не может быть null.",
            "max_string_length": "Значение top записано слишком длинной строкой.",
        },
    )

    def to_internal_value(self, data):
        if hasattr(data, "getlist"):
            repeated = {
                name: ["Параметр должен быть передан только один раз."]
                for name in self.fields
                if len(data.getlist(name)) > 1
            }
            if repeated:
                raise serializers.ValidationError(repeated)
            data = data.dict()
        if isinstance(data, Mapping):
            unknown = data.keys() - self.fields.keys()
            if unknown:
                raise serializers.ValidationError(
                    {name: ["Неизвестный параметр."] for name in sorted(unknown)}
                )
        return super().to_internal_value(data)

    def validate_top(self, value):
        try:
            CryptoCollection._validate_limit(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        return value


class TaskIdentifierSerializer(serializers.Serializer):
    task_id = serializers.UUIDField(
        error_messages={
            "invalid": "task_id должен быть UUID.",
            "required": "Передайте task_id.",
            "null": "task_id не может быть null.",
        },
    )
