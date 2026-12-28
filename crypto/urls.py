from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import (
    CoinHistoryViewSet,
    MarketStatsView,
    PortfolioViewSet,
    SnapshotTaskCreateView,
    SnapshotViewSet,
    TaskStatusView,
    TopMoversView,
    VolumeLeadersView,
    WatchlistViewSet,
)

router = DefaultRouter()
router.register("snapshots", SnapshotViewSet, basename="snapshot")
router.register("coins", CoinHistoryViewSet, basename="coin-history")
router.register("watchlist", WatchlistViewSet, basename="watchlist")
router.register("portfolio", PortfolioViewSet, basename="portfolio")

urlpatterns = [
    path(
        "tasks/snapshots/",
        SnapshotTaskCreateView.as_view(),
        name="snapshot-task-create",
    ),
    path("tasks/<str:task_id>/", TaskStatusView.as_view(), name="task-status"),
    path("analytics/market-stats/", MarketStatsView.as_view(), name="market-stats"),
    path("analytics/top-movers/", TopMoversView.as_view(), name="top-movers"),
    path(
        "analytics/volume-leaders/", VolumeLeadersView.as_view(), name="volume-leaders"
    ),
] + router.urls
