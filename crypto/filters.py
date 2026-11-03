from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from math import inf, isfinite, nextafter
from typing import TypeVar, cast

from django import forms
from django.db.models import Model, OuterRef, QuerySet, Subquery, Sum
from django.db.models.functions import Coalesce
from django_filters import rest_framework as filters
from rest_framework.exceptions import ValidationError
from rest_framework.filters import OrderingFilter
from rest_framework.request import Request
from rest_framework.views import APIView

from .models import CoinPrice
from .serializers import CoinPriceFilterSerializer, repeated_parameter_errors

_Model = TypeVar("_Model", bound=Model)
_Row = TypeVar("_Row")
_PRICE_BOUNDS = ("min_price", "max_price")
_INVALID_PRICE = "Введите конечное число."


class _PriceBoundaryField(forms.DecimalField):
    default_error_messages = {"invalid": _INVALID_PRICE}

    def clean(self, value: object) -> Decimal | None:
        if value == "":
            raise forms.ValidationError(_INVALID_PRICE, code="invalid")
        if isinstance(value, str) and len(value) > 1000:
            raise forms.ValidationError(
                "Число записано слишком длинной строкой.", code="max_string_length"
            )
        bound = cast(Decimal | None, super().clean(value))
        if bound is None:
            return None
        if bound < 0:
            raise forms.ValidationError(
                "Значение должно быть не меньше 0.", code="min_value"
            )
        if not isfinite(float(bound)):
            raise forms.ValidationError(_INVALID_PRICE, code="invalid")
        return bound


class _PriceBoundaryFilter(filters.NumberFilter):
    field_class = _PriceBoundaryField

    def get_max_validator(self) -> None:
        # Допустимый диапазон задаёт FloatField, а не стандартный предел 1e50.
        return None

    def filter(
        self, qs: QuerySet[CoinPrice], value: Decimal | None
    ) -> QuerySet[CoinPrice]:
        if value is None:
            return qs
        bound = float(value)
        stored_value = Decimal.from_float(bound)
        # Сдвиг к соседнему float сохраняет включающие границы в SQL.
        if self.lookup_expr == "gte" and stored_value < value:
            bound = nextafter(bound, inf)
        elif self.lookup_expr == "lte" and stored_value > value:
            bound = nextafter(bound, -inf)
        return cast(QuerySet[CoinPrice], super().filter(qs, bound))


class CoinPriceFilterForm(forms.Form):
    def clean(self) -> dict[str, object]:
        cleaned = super().clean() or {}
        if repeated := repeated_parameter_errors(self.data, _PRICE_BOUNDS):
            # Повторы имеют приоритет над ошибками отдельных значений.
            self.errors.clear()
            raise forms.ValidationError(
                {
                    name: [
                        forms.ValidationError(message, code="invalid")
                        for message in messages
                    ]
                    for name, messages in repeated.items()
                }
            )
        if self.errors:
            return cleaned
        bounds = {
            name: value
            for name in _PRICE_BOUNDS
            if isinstance(value := cleaned.get(name), Decimal)
        }
        try:
            CoinPriceFilterSerializer().validate(bounds)
        except ValidationError as exc:
            assert isinstance(exc.detail, dict)
            raise forms.ValidationError(
                {
                    name: forms.ValidationError(str(message), code="invalid")
                    for name, message in exc.detail.items()
                }
            ) from exc
        return cleaned


class CoinPriceFilterSet(filters.FilterSet):
    symbol = filters.CharFilter(field_name="symbol", lookup_expr="iexact", strip=False)
    min_price = _PriceBoundaryFilter(field_name="price", lookup_expr="gte")
    max_price = _PriceBoundaryFilter(field_name="price", lookup_expr="lte")

    class Meta:
        model = CoinPrice
        fields = ("symbol", "min_price", "max_price")
        form = CoinPriceFilterForm


class SnapshotOrderingFilter(OrderingFilter):
    def filter_queryset(
        self, request: Request, queryset: QuerySet[_Model, _Row], view: APIView
    ) -> QuerySet[_Model, _Row]:
        if getattr(view, "action", None) == "retrieve":
            return queryset
        ordering: Sequence[str] | None = self.get_ordering(request, queryset, view)
        if not ordering:
            return queryset
        fields = list(ordering)
        if any(field.lstrip("-") == "total_market_cap" for field in fields):
            totals = (
                CoinPrice.objects.filter(snapshot_id=OuterRef("pk"))
                .order_by()
                .values("snapshot_id")
                .annotate(total=Sum("market_cap"))
                .values("total")
            )
            # Keep the aggregate inside the ordering subquery so pagination's
            # COUNT retains all filters without joining/grouping every price.
            queryset = cast(
                QuerySet[_Model, _Row],
                queryset.alias(total_market_cap=Coalesce(Subquery(totals), 0.0)),
            )
        if not any(field.lstrip("-") == "id" for field in fields):
            fields.append("-id" if fields[0].startswith("-") else "id")
        return queryset.order_by(*fields)
