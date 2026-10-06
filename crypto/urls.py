from rest_framework.routers import DefaultRouter

from .views import CoinHistoryViewSet, SnapshotViewSet


router = DefaultRouter()
router.register("snapshots", SnapshotViewSet, basename="snapshot")
router.register("coins", CoinHistoryViewSet, basename="coin-history")

urlpatterns = router.urls
