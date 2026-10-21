from typing import ClassVar

from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.generics import GenericAPIView
from rest_framework.mixins import ListModelMixin
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import GenericViewSet, ModelViewSet
from rest_framework_simplejwt.authentication import JWTAuthentication

from provider_factory import create_exchange_provider
from providers import ProviderUnavailableError

from . import services
from .models import CoinPrice, Snapshot
from .serializers import (
    CoinHistorySerializer,
    CoinPriceFilterSerializer,
    CoinPriceSerializer,
    MarketStatsSerializer,
    SnapshotDetailSerializer,
    SnapshotListSerializer,
    WatchlistItemSerializer,
)


class MarketStatsView(GenericAPIView):
    permission_classes = (AllowAny,)
    http_method_names = ("get", "head", "options")
    serializer_class = MarketStatsSerializer

    def get(self, request, *args, **kwargs):
        serializer = self.get_serializer(services.get_market_stats())
        return Response(serializer.data)


class TopMoversView(APIView):
    permission_classes = (AllowAny,)
    http_method_names = ("get", "head", "options")

    def get(self, request, *args, **kwargs):
        serializer = CoinPriceSerializer(services.list_top_movers(), many=True)
        return Response(serializer.data)


class VolumeLeadersView(APIView):
    permission_classes = (AllowAny,)
    http_method_names = ("get", "head", "options")

    def get(self, request, *args, **kwargs):
        serializer = CoinPriceSerializer(services.list_volume_leaders(), many=True)
        return Response(serializer.data)


class SnapshotViewSet(ModelViewSet):
    http_method_names = ["get", "head", "options"]
    queryset = Snapshot.objects.order_by("-created_at", "-id")

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action == "retrieve":
            queryset = queryset.prefetch_related("prices")
        return queryset

    def get_serializer_class(self):
        if self.action == "retrieve":
            return SnapshotDetailSerializer
        return SnapshotListSerializer


class CoinHistoryViewSet(ListModelMixin, GenericViewSet):
    http_method_names = ["get", "head", "options"]
    serializer_class = CoinHistorySerializer
    queryset = CoinPrice.objects.select_related("snapshot").order_by(
        "snapshot__created_at", "snapshot_id", "id"
    )

    def get_queryset(self):
        queryset = super().get_queryset()
        symbol = self.request.query_params.get("symbol")
        if symbol:
            queryset = queryset.filter(symbol__iexact=symbol)
        filters = CoinPriceFilterSerializer(data=self.request.query_params)
        filters.is_valid(raise_exception=True)
        return services.filter_coin_prices(queryset=queryset, **filters.validated_data)


class WatchlistViewSet(ListModelMixin, GenericViewSet):
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAuthenticated]
    http_method_names = ["get", "post", "delete", "head", "options"]
    lookup_value_regex = "[0-9]+"
    serializer_class = WatchlistItemSerializer

    error_responses: ClassVar[
        dict[type[Exception], tuple[str, int]]
    ] = {
        services.InvalidSymbolError: ("invalid_symbol", status.HTTP_400_BAD_REQUEST),
        services.UnknownSymbolError: ("unknown_symbol", status.HTTP_400_BAD_REQUEST),
        services.DuplicateWatchlistItemError: (
            "duplicate_watchlist_item",
            status.HTTP_409_CONFLICT,
        ),
        ProviderUnavailableError: (
            "provider_unavailable",
            status.HTTP_503_SERVICE_UNAVAILABLE,
        ),
        services.WatchlistItemNotFoundError: (
            "watchlist_item_not_found",
            status.HTTP_404_NOT_FOUND,
        ),
    }

    def get_queryset(self):
        return services.list_watchlist_items(user=self.request.user)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        item = services.add_watchlist_item(
            user=request.user,
            symbol=serializer.validated_data["symbol"],
            provider=create_exchange_provider(),
        )
        return Response(self.get_serializer(item).data, status=status.HTTP_201_CREATED)

    def destroy(self, request, *args, **kwargs):
        services.remove_watchlist_item(user=request.user, item_id=kwargs["pk"])
        return Response(status=status.HTTP_204_NO_CONTENT)

    def handle_exception(self, exc):
        if isinstance(exc, ValidationError):
            return Response(
                {
                    "code": "invalid_symbol",
                    "detail": "Передайте JSON-объект с полем symbol.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        for error_class, (code, response_status) in self.error_responses.items():
            if isinstance(exc, error_class):
                detail = str(exc)
                if isinstance(exc, ProviderUnavailableError):
                    detail = (
                        "Провайдер временно недоступен. Повторите запрос позже."
                    )
                return Response({"code": code, "detail": detail}, status=response_status)
        return super().handle_exception(exc)
