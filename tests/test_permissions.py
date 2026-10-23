from types import SimpleNamespace

import pytest
from django.contrib.auth.models import AnonymousUser, User
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from crypto.permissions import IsAdminOrReadOnly


@pytest.mark.parametrize("role", ["anonymous", "user", "staff"])
@pytest.mark.parametrize(
    "method", ["GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"]
)
def test_admin_or_read_only_method_and_role_matrix(method, role):
    request = Request(APIRequestFactory().generic(method, "/"))
    request.user = (
        AnonymousUser() if role == "anonymous" else User(is_staff=role == "staff")
    )

    allowed = IsAdminOrReadOnly().has_permission(request, APIView())

    assert allowed is (method in {"GET", "HEAD", "OPTIONS"} or role == "staff")


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_staff_flag_without_authentication_does_not_allow_writes(method):
    request = Request(APIRequestFactory().generic(method, "/"))
    # Проверяем противоречивые флаги без зависимости от модели пользователя.
    request.user = SimpleNamespace(is_authenticated=False, is_staff=True)  # type: ignore[assignment]

    assert IsAdminOrReadOnly().has_permission(request, APIView()) is False
