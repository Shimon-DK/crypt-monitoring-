from rest_framework.viewsets import ModelViewSet

from .models import Snapshot
from .serializers import SnapshotDetailSerializer, SnapshotListSerializer


class SnapshotViewSet(ModelViewSet):
    http_method_names = ["get", "head", "options"]
    queryset = Snapshot.objects.order_by("-created_at", "-id").prefetch_related("prices")

    def get_serializer_class(self):
        if self.action == "retrieve":
            return SnapshotDetailSerializer
        return SnapshotListSerializer
