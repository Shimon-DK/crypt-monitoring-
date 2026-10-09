from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import (
    CoinHistoryViewSet,
    MarketStatsView,
    SnapshotViewSet,
    TopMoversView,
    VolumeLeadersView,
    WatchlistViewSet,
)

router = DefaultRouter()
router.register("snapshots", SnapshotViewSet, basename="snapshot")
router.register("coins", CoinHistoryViewSet, basename="coin-history")
router.register("watchlist", WatchlistViewSet, basename="watchlist")

urlpatterns = [
    path("analytics/market-stats/", MarketStatsView.as_view(), name="market-stats"),
    path("analytics/top-movers/", TopMoversView.as_view(), name="top-movers"),
    path("analytics/volume-leaders/", VolumeLeadersView.as_view(), name="volume-leaders"),
] + router.urls
