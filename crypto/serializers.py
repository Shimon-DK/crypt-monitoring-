from collections.abc import Iterable, Mapping
from decimal import Decimal, getcontext
from typing import Any, TypedDict, cast
from uuid import UUID

from django.contrib.auth import get_user_model
from django.http import QueryDict
from rest_framework import serializers
from rest_framework_simplejwt.exceptions import AuthenticationFailed
from rest_framework_simplejwt.serializers import (
    TokenRefreshSerializer as SimpleJWTTokenRefreshSerializer,
)

from .models import SYMBOL_MAX_LENGTH, CoinPrice, Snapshot, WatchlistItem
from .portfolio_service import (
    BuyResult,
    PortfolioPositionView,
    PortfolioSummary,
    SellResult,
)
from .services import MarketStats
from .snapshot_service import SNAPSHOT_SOURCES


class UserTokenRefreshSerializer(SimpleJWTTokenRefreshSerializer):
    def validate(self, attrs: dict[str, Any]) -> dict[str, str]:
        try:
            return super().validate(attrs)
        except get_user_model().DoesNotExist:
            raise AuthenticationFailed(
                str(self.error_messages["no_active_account"]), "no_active_account"
            ) from None


def repeated_parameter_errors(
    data: object, field_names: Iterable[str]
) -> dict[str, list[str]]:
    if not isinstance(data, QueryDict):
        return {}
    return {
        name: ["Параметр должен быть передан только один раз."]
        for name in field_names
        if len(data.getlist(name)) > 1
    }


class CoinPriceFilterSerializer(serializers.Serializer[dict[str, Decimal]]):
    def validate(self, attrs: dict[str, Decimal]) -> dict[str, Decimal]:
        min_price = attrs.get("min_price")
        max_price = attrs.get("max_price")
        if min_price is not None and max_price is not None and min_price > max_price:
            raise serializers.ValidationError(
                {"max_price": "Значение max_price должно быть не меньше min_price."}
            )
        return attrs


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


class PortfolioBuyRequest(TypedDict):
    symbol: str
    amount: Decimal


class PortfolioSellRequest(TypedDict):
    position_id: int
    amount: Decimal


class PortfolioSymbolField(serializers.CharField):
    def to_internal_value(self, data: object) -> str:
        if not isinstance(data, str):
            raise serializers.ValidationError("symbol должен быть строкой.")
        return super().to_internal_value(data)


class PortfolioBuyRequestSerializer(serializers.Serializer[PortfolioBuyRequest]):
    symbol = PortfolioSymbolField(
        max_length=SYMBOL_MAX_LENGTH,
        trim_whitespace=True,
    )
    amount = serializers.DecimalField(
        max_digits=30,
        decimal_places=18,
        min_value=Decimal("0.000000000000000001"),
    )


class PortfolioSellRequestSerializer(serializers.Serializer[PortfolioSellRequest]):
    position_id = serializers.IntegerField(min_value=1)
    amount = serializers.DecimalField(
        max_digits=30,
        decimal_places=18,
        min_value=Decimal("0.000000000000000001"),
    )


class PortfolioPositionResponseSerializer(
    serializers.Serializer[PortfolioPositionView]
):
    id = serializers.IntegerField()
    symbol = serializers.CharField()
    amount = serializers.DecimalField(
        max_digits=30, decimal_places=18, coerce_to_string=True
    )
    buy_price = serializers.DecimalField(
        max_digits=30, decimal_places=12, coerce_to_string=True
    )
    bought_at = serializers.DateTimeField()
    current_price = serializers.DecimalField(
        max_digits=30,
        decimal_places=12,
        coerce_to_string=True,
        allow_null=True,
    )
    current_value = serializers.DecimalField(
        max_digits=60,
        decimal_places=30,
        coerce_to_string=True,
        allow_null=True,
    )
    unrealized_profit_loss = serializers.DecimalField(
        max_digits=60,
        decimal_places=30,
        coerce_to_string=True,
        allow_null=True,
    )


class PortfolioTradePositionResponseSerializer(serializers.Serializer[object]):
    id = serializers.IntegerField()
    symbol = serializers.CharField()
    amount = serializers.DecimalField(
        max_digits=30, decimal_places=18, coerce_to_string=True
    )
    buy_price = serializers.DecimalField(
        max_digits=30, decimal_places=12, coerce_to_string=True
    )
    bought_at = serializers.DateTimeField()


class PortfolioAggregateDecimalField(serializers.DecimalField):
    def quantize(self, value: Decimal) -> Decimal:
        if self.decimal_places is None:
            return value
        context = getcontext().copy()
        context.prec = max(
            context.prec,
            max(1, value.adjusted() + 1) + self.decimal_places + 1,
        )
        return value.quantize(
            Decimal(1).scaleb(-self.decimal_places),
            rounding=self.rounding,
            context=context,
        )


class PortfolioBuyResponseSerializer(serializers.Serializer[BuyResult]):
    position = PortfolioTradePositionResponseSerializer()
    price = serializers.DecimalField(
        max_digits=30, decimal_places=12, coerce_to_string=True
    )
    spent = serializers.DecimalField(
        max_digits=60, decimal_places=30, coerce_to_string=True
    )
    balance = serializers.DecimalField(
        max_digits=60, decimal_places=30, coerce_to_string=True
    )


class PortfolioSellResponseSerializer(serializers.Serializer[SellResult]):
    position_id = serializers.IntegerField()
    amount_sold = serializers.DecimalField(
        max_digits=30, decimal_places=18, coerce_to_string=True
    )
    price = serializers.DecimalField(
        max_digits=30, decimal_places=12, coerce_to_string=True
    )
    proceeds = serializers.DecimalField(
        max_digits=60, decimal_places=30, coerce_to_string=True
    )
    remaining_amount = serializers.DecimalField(
        max_digits=30,
        decimal_places=18,
        coerce_to_string=True,
        allow_null=True,
    )
    balance = serializers.DecimalField(
        max_digits=60, decimal_places=30, coerce_to_string=True
    )


class PortfolioSummaryResponseSerializer(serializers.Serializer[PortfolioSummary]):
    cash_balance = serializers.DecimalField(
        max_digits=60, decimal_places=30, coerce_to_string=True
    )
    cost_basis = PortfolioAggregateDecimalField(
        max_digits=None, decimal_places=30, coerce_to_string=True
    )
    holdings_value = PortfolioAggregateDecimalField(
        max_digits=None,
        decimal_places=30,
        coerce_to_string=True,
        allow_null=True,
    )
    total_value = PortfolioAggregateDecimalField(
        max_digits=None,
        decimal_places=30,
        coerce_to_string=True,
        allow_null=True,
    )
    unrealized_profit_loss = PortfolioAggregateDecimalField(
        max_digits=None,
        decimal_places=30,
        coerce_to_string=True,
        allow_null=True,
    )
    unpriced_positions = serializers.IntegerField()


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
        if repeated := repeated_parameter_errors(data, self.fields):
            raise serializers.ValidationError(repeated)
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
