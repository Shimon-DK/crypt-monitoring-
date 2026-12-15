from django.conf import settings
from django.contrib import admin
from django.urls import URLPattern, URLResolver, include, path, re_path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from crypto.health import health
from crypto.views import APITokenObtainPairView, APITokenRefreshView

api_urlpatterns: list[URLPattern | URLResolver] = [
    path("schema/", SpectacularAPIView.as_view(), name="schema"),
    path(
        "docs/",
        SpectacularSwaggerView.as_view(url_name="schema"),
        name="swagger-ui",
    ),
    path(
        "token/",
        APITokenObtainPairView.as_view(),
        name="token_obtain_pair",
    ),
    path(
        "token/refresh/",
        APITokenRefreshView.as_view(),
        name="token_refresh",
    ),
    path("", include("crypto.urls")),
]

urlpatterns: list[URLPattern | URLResolver] = [
    path("health/", health, name="health"),
    path("admin/", admin.site.urls),
    re_path(r"^api/(?P<version>v1)/", include(api_urlpatterns)),
]

if settings.PROMETHEUS_ENABLED:
    from django_prometheus.exports import ExportToDjangoView  # type: ignore[import-untyped]

    urlpatterns.append(path("metrics/", ExportToDjangoView, name="metrics"))

if settings.DEBUG_TOOLBAR_ENABLED:
    from debug_toolbar.toolbar import debug_toolbar_urls

    urlpatterns += debug_toolbar_urls()
