from django.conf import settings
from django.contrib import admin
from django.urls import URLPattern, URLResolver, include, path, re_path
from drf_spectacular.utils import extend_schema
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from rest_framework_simplejwt.serializers import (
    TokenObtainPairSerializer,
    TokenRefreshSerializer,
)
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from crypto import schema
from crypto.serializers import UserTokenRefreshSerializer

api_urlpatterns: list[URLPattern | URLResolver] = [
    path("schema/", SpectacularAPIView.as_view(), name="schema"),
    path(
        "docs/",
        SpectacularSwaggerView.as_view(url_name="schema"),
        name="swagger-ui",
    ),
    path(
        "token/",
        extend_schema(
            responses={
                200: TokenObtainPairSerializer,
                400: schema.VALIDATION_ERROR,
                **schema.PUBLIC_ERRORS,
            }
        )(TokenObtainPairView).as_view(),
        name="token_obtain_pair",
    ),
    path(
        "token/refresh/",
        extend_schema(
            # Keep SimpleJWT's schema extension for the unchanged wire format.
            request=TokenRefreshSerializer,
            responses={
                200: TokenRefreshSerializer,
                400: schema.VALIDATION_ERROR,
                **schema.PUBLIC_ERRORS,
            },
        )(TokenRefreshView).as_view(serializer_class=UserTokenRefreshSerializer),
        name="token_refresh",
    ),
    path("", include("crypto.urls")),
]

urlpatterns: list[URLPattern | URLResolver] = [
    path("admin/", admin.site.urls),
    re_path(r"^api/(?P<version>v1)/", include(api_urlpatterns)),
]

if settings.DEBUG_TOOLBAR_ENABLED:
    from debug_toolbar.toolbar import debug_toolbar_urls

    urlpatterns += debug_toolbar_urls()
