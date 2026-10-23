from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation
from math import inf, isfinite, nextafter
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from django.contrib.auth import get_user_model
from django.http import QueryDict
from rest_framework import serializers
from rest_framework_simplejwt.exceptions import AuthenticationFailed
from rest_framework_simplejwt.serializers import (
    TokenRefreshSerializer as SimpleJWTTokenRefreshSerializer,
)

from .models import CoinPrice, Snapshot, WatchlistItem
from .services import MarketStats
from .snapshot_service import SNAPSHOT_SOURCES

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise

_PRICE_FILTER_ERRORS: dict[str, "StrOrPromise"] = {
    "invalid": "Введите конечное число.",
    "min_value": "Значение должно быть не меньше 0.",
    "max_string_length": "Число записано слишком длинной строкой.",
    "overflow": "Число выходит за допустимый диапазон.",
    "null": "Значение не может быть null.",
}


class UserTokenRefreshSerializer(SimpleJWTTokenRefreshSerializer):
    def validate(self, attrs: dict[str, Any]) -> dict[str, str]:
        try:
            return super().validate(attrs)
        except get_user_model().DoesNotExist:
            raise AuthenticationFailed(
                str(self.error_messages["no_active_account"]), "no_active_account"
            ) from None


def _validate_unique_parameters(data: object, field_names: Iterable[str]) -> None:
    if isinstance(data, QueryDict):
        repeated = {
            name: ["Параметр должен быть передан только один раз."]
            for name in field_names
            if len(data.getlist(name)) > 1
        }
        if repeated:
            raise serializers.ValidationError(repeated)


class _PriceBoundaryField(serializers.FloatField):
    # DRF описывает FloatField через float, здесь Decimal сохраняет точность границ.
    def to_internal_value(self, data: object) -> Decimal:  # type: ignore[override]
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


class CoinPriceFilterSerializer(serializers.Serializer[dict[str, float]]):
    min_price = _PriceBoundaryField(
        required=False, min_value=0, error_messages=_PRICE_FILTER_ERRORS
    )
    max_price = _PriceBoundaryField(
        required=False, min_value=0, error_messages=_PRICE_FILTER_ERRORS
    )

    def to_internal_value(self, data: object) -> dict[str, Decimal]:
        _validate_unique_parameters(data, self.fields)
        if isinstance(data, QueryDict):
            # Преобразуем параметры в словарь, чтобы DRF проверял пустые значения.
            data = {name: data[name] for name in self.fields.keys() if name in data}
        # DRF возвращает Any; оба объявленных поля преобразуют значения в Decimal.
        return cast(dict[str, Decimal], super().to_internal_value(data))

    def validate(self, attrs: dict[str, Decimal]) -> dict[str, float]:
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


class CoinPriceSerializer(serializers.ModelSerializer[CoinPrice]):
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


class CoinHistorySerializer(serializers.ModelSerializer[CoinPrice]):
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


class SnapshotListSerializer(serializers.ModelSerializer[Snapshot]):
    class Meta:
        model = Snapshot
        fields = ("id", "created_at")


class SnapshotDetailSerializer(serializers.ModelSerializer[Snapshot]):
    prices = CoinPriceSerializer(many=True, read_only=True)

    class Meta:
        model = Snapshot
        fields = ("id", "created_at", "prices")


class WatchlistItemSerializer(serializers.Serializer[WatchlistItem]):
    id = serializers.IntegerField(read_only=True)
    # Исходный тип и пробелы сохраняются для проверки symbol в сервисе.
    symbol = serializers.JSONField(allow_null=True)


class MarketStatsSerializer(serializers.Serializer[MarketStats]):
    min_price = serializers.FloatField(read_only=True, allow_null=True)
    max_price = serializers.FloatField(read_only=True, allow_null=True)
    avg_price = serializers.FloatField(read_only=True, allow_null=True)
    total_market_cap = serializers.FloatField(read_only=True, allow_null=True)


class SnapshotTaskRequestSerializer(serializers.Serializer[dict[str, str | int]]):
    default_error_messages = {
        "invalid": "Передайте JSON-объект с параметрами source и top.",
        "null": "Передайте JSON-объект с параметрами source и top.",
    }
    # DRF metaclass забирает поле; stubs видят конфликт с Field.source.
    source = serializers.ChoiceField(  # type: ignore[assignment]
        choices=SNAPSHOT_SOURCES,
        default="cmc",
        error_messages={
            "invalid_choice": "source должен быть coingecko или cmc.",
            "null": "source не может быть null.",
        },
    )
    top = serializers.IntegerField(
        default=3,
        min_value=1,
        error_messages={
            "invalid": "top должен быть целым числом.",
            "null": "top не может быть null.",
            "max_string_length": "Значение top записано слишком длинной строкой.",
            "min_value": "limit должен быть не меньше 1",
        },
    )

    def to_internal_value(self, data: object) -> dict[str, str | int]:
        _validate_unique_parameters(data, self.fields)
        if isinstance(data, QueryDict):
            data = data.dict()
        if isinstance(data, Mapping):
            unknown = data.keys() - self.fields.keys()
            if unknown:
                raise serializers.ValidationError(
                    {name: ["Неизвестный параметр."] for name in sorted(unknown)}
                )
        # ChoiceField и IntegerField фиксируют типы успешно разобранных значений.
        return cast(dict[str, str | int], super().to_internal_value(data))


class TaskIdentifierSerializer(serializers.Serializer[dict[str, UUID]]):
    task_id = serializers.UUIDField(
        error_messages={
            "invalid": "task_id должен быть UUID.",
            "required": "Передайте task_id.",
            "null": "task_id не может быть null.",
        },
    )
