from rest_framework.mixins import ListModelMixin
from rest_framework.viewsets import GenericViewSet, ModelViewSet

from .models import CoinPrice, Snapshot
from .serializers import (
    CoinHistorySerializer,
    SnapshotDetailSerializer,
    SnapshotListSerializer,
)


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
        return queryset
