from __future__ import annotations

from collections.abc import Sequence
from typing import TypeVar, cast

from django import forms
from django.db.models import Model, OuterRef, QuerySet, Subquery, Sum
from django.db.models.functions import Coalesce
from django_filters import rest_framework as filters
from rest_framework.filters import OrderingFilter
from rest_framework.request import Request
from rest_framework.views import APIView

from .models import CoinPrice
from .serializers import CoinPriceFilterSerializer

_Model = TypeVar("_Model", bound=Model)
_Row = TypeVar("_Row")


class CoinPriceFilterForm(forms.Form):
    def clean(self) -> dict[str, object]:
        cleaned = super().clean() or {}
        # Сохраняем ошибки, повторы параметров и точность границ существующего API.
        validation = CoinPriceFilterSerializer(data=self.data)
        if not validation.is_valid():
            raise forms.ValidationError(
                {
                    name: [
                        forms.ValidationError(str(error), code=error.code)
                        for error in errors
                    ]
                    for name, errors in validation.errors.items()
                }
            )
        cleaned.update(validation.validated_data)
        return cleaned


class CoinPriceFilterSet(filters.FilterSet):
    symbol = filters.Filter(field_name="symbol", lookup_expr="iexact")
    min_price = filters.Filter(field_name="price", lookup_expr="gte")
    max_price = filters.Filter(field_name="price", lookup_expr="lte")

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
