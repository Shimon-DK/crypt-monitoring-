from __future__ import annotations

from typing import TYPE_CHECKING

from rest_framework.request import Request
from rest_framework.throttling import UserRateThrottle as DRFUserRateThrottle

if TYPE_CHECKING:
    from rest_framework.views import APIView


class UserRateThrottle(DRFUserRateThrottle):
    def get_cache_key(self, request: Request, view: APIView) -> str | None:
        if not request.user.is_authenticated or request.user.is_superuser:
            return None
        return super().get_cache_key(request, view)


class AdminRateThrottle(DRFUserRateThrottle):
    scope = "admin"

    def get_cache_key(self, request: Request, view: APIView) -> str | None:
        if not request.user.is_authenticated or not request.user.is_superuser:
            return None
        return super().get_cache_key(request, view)
