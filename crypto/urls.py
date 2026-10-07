from rest_framework.routers import DefaultRouter

from .views import CoinHistoryViewSet, SnapshotViewSet, WatchlistViewSet


router = DefaultRouter()
router.register("snapshots", SnapshotViewSet, basename="snapshot")
router.register("coins", CoinHistoryViewSet, basename="coin-history")
router.register("watchlist", WatchlistViewSet, basename="watchlist")

urlpatterns = router.urls
