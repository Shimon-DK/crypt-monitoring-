from __future__ import annotations

import json
from typing import ClassVar, cast

from celery.result import AsyncResult
from django.contrib.auth.models import User
from django.db.models import Model, QuerySet
from kombu.exceptions import DecodeError, OperationalError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError
from rest_framework import status
from rest_framework.exceptions import (
    AuthenticationFailed,
    ErrorDetail,
    NotAuthenticated,
    ValidationError,
)
from rest_framework.generics import GenericAPIView
from rest_framework.mixins import ListModelMixin
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import GenericViewSet, ModelViewSet
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken

from config import celery_app
from provider_factory import create_exchange_provider
from providers import ProviderUnavailableError

from . import services
from .models import CoinPrice, Snapshot, WatchlistItem
from .serializers import (
    CoinHistorySerializer,
    CoinPriceFilterSerializer,
    CoinPriceSerializer,
    MarketStatsSerializer,
    SnapshotDetailSerializer,
    SnapshotListSerializer,
    SnapshotTaskRequestSerializer,
    TaskIdentifierSerializer,
    WatchlistItemSerializer,
)
from .tasks import collect_snapshot


class MarketStatsView(GenericAPIView[Model]):
    permission_classes = (AllowAny,)
    http_method_names = ("get", "head", "options")
    # DRF допускает немодельный Serializer; generic в stubs ограничен Model.
    serializer_class = MarketStatsSerializer  # type: ignore[assignment]

    def get(self, request: Request, *args: object, **kwargs: str) -> Response:
        serializer = self.get_serializer(services.get_market_stats())
        return Response(serializer.data)


class TopMoversView(APIView):
    permission_classes = (AllowAny,)
    http_method_names = ("get", "head", "options")

    def get(self, request: Request, *args: object, **kwargs: str) -> Response:
        serializer = CoinPriceSerializer(services.list_top_movers(), many=True)
        return Response(serializer.data)


class VolumeLeadersView(APIView):
    permission_classes = (AllowAny,)
    http_method_names = ("get", "head", "options")

    def get(self, request: Request, *args: object, **kwargs: str) -> Response:
        serializer = CoinPriceSerializer(services.list_volume_leaders(), many=True)
        return Response(serializer.data)


class SnapshotViewSet(ModelViewSet[Snapshot]):
    http_method_names = ["get", "head", "options"]
    queryset = Snapshot.objects.order_by("-created_at", "-id")

    def get_queryset(self) -> QuerySet[Snapshot]:
        queryset = super().get_queryset()
        if self.action == "retrieve":
            queryset = queryset.prefetch_related("prices")
        return queryset

    def get_serializer_class(
        self,
    ) -> type[SnapshotDetailSerializer] | type[SnapshotListSerializer]:
        if self.action == "retrieve":
            return SnapshotDetailSerializer
        return SnapshotListSerializer


class CoinHistoryViewSet(ListModelMixin, GenericViewSet[CoinPrice]):
    http_method_names = ["get", "head", "options"]
    serializer_class = CoinHistorySerializer
    queryset = CoinPrice.objects.select_related("snapshot").order_by(
        "snapshot__created_at", "snapshot_id", "id"
    )

    def get_queryset(self) -> QuerySet[CoinPrice]:
        queryset = super().get_queryset()
        symbol = self.request.query_params.get("symbol")
        if symbol:
            queryset = queryset.filter(symbol__iexact=symbol)
        filters = CoinPriceFilterSerializer(data=self.request.query_params)
        filters.is_valid(raise_exception=True)
        return services.filter_coin_prices(queryset=queryset, **filters.validated_data)


class WatchlistViewSet(ListModelMixin, GenericViewSet[WatchlistItem]):
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAuthenticated]
    http_method_names = ["get", "post", "delete", "head", "options"]
    lookup_value_regex = "[0-9]+"
    serializer_class = WatchlistItemSerializer

    error_responses: ClassVar[dict[type[Exception], tuple[str, int]]] = {
        services.InvalidSymbolError: ("invalid_symbol", status.HTTP_400_BAD_REQUEST),
        services.UnknownSymbolError: ("unknown_symbol", status.HTTP_400_BAD_REQUEST),
        services.DuplicateWatchlistItemError: (
            "duplicate_watchlist_item",
            status.HTTP_409_CONFLICT,
        ),
        ProviderUnavailableError: (
            "provider_unavailable",
            status.HTTP_503_SERVICE_UNAVAILABLE,
        ),
        services.WatchlistItemNotFoundError: (
            "watchlist_item_not_found",
            status.HTTP_404_NOT_FOUND,
        ),
    }

    def get_queryset(self) -> QuerySet[WatchlistItem]:
        # JWTAuthentication и IsAuthenticated гарантируют модель User.
        return services.list_watchlist_items(user=cast(User, self.request.user))

    def create(self, request: Request, *args: object, **kwargs: str) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        item = services.add_watchlist_item(
            user=cast(User, request.user),
            symbol=serializer.validated_data["symbol"],
            provider=create_exchange_provider(),
        )
        return Response(self.get_serializer(item).data, status=status.HTTP_201_CREATED)

    def destroy(self, request: Request, *args: object, **kwargs: str) -> Response:
        services.remove_watchlist_item(
            user=cast(User, request.user), item_id=kwargs["pk"]
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    def handle_exception(self, exc: Exception) -> Response:
        if isinstance(exc, ValidationError):
            return Response(
                {
                    "code": "invalid_symbol",
                    "detail": "Передайте JSON-объект с полем symbol.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        for error_class, (code, response_status) in self.error_responses.items():
            if isinstance(exc, error_class):
                detail = str(exc)
                if isinstance(exc, ProviderUnavailableError):
                    detail = "Провайдер временно недоступен. Повторите запрос позже."
                return Response(
                    {"code": code, "detail": detail}, status=response_status
                )
        return super().handle_exception(exc)


class TaskStaffPermission(IsAdminUser):
    message = "Управление задачами доступно только сотрудникам."


class TaskAPIView(GenericAPIView[Model]):
    authentication_classes = (JWTAuthentication,)
    permission_classes = (TaskStaffPermission,)

    def handle_exception(self, exc: Exception) -> Response:
        redis_reconnect_failed = isinstance(exc, RuntimeError) and isinstance(
            exc.__cause__, (RedisConnectionError, RedisTimeoutError)
        )
        if redis_reconnect_failed or isinstance(
            exc, (OperationalError, RedisError, OSError)
        ):
            return self.service_unavailable()
        if isinstance(exc, DecodeError):
            return self.invalid_task_result()
        self._localize_authentication_error(exc)
        return super().handle_exception(exc)

    def _localize_authentication_error(self, exc: Exception) -> None:
        if isinstance(exc, (NotAuthenticated, AuthenticationFailed)):
            if isinstance(exc, NotAuthenticated):
                message = "Для доступа требуется авторизация по JWT."
            elif isinstance(exc, InvalidToken):
                message = "Токен недействителен или срок его действия истек."
            else:
                message = "Не удалось выполнить авторизацию по JWT."
            if isinstance(exc.detail, dict):
                exc.detail["detail"] = ErrorDetail(message, code=exc.default_code)
                for item in exc.detail.get("messages", []):
                    # InvalidToken хранит список словарей с описанием ошибок JWT.
                    cast(dict[str, object], item)["message"] = ErrorDetail(
                        message, code=exc.default_code
                    )
            else:
                exc.detail = ErrorDetail(message, code=exc.default_code)

    def service_unavailable(self) -> Response:
        return Response(
            {
                "code": "task_service_unavailable",
                "detail": "Сервис фоновых задач временно недоступен.",
            },
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    def invalid_task_result(self) -> Response:
        return Response(
            {
                "code": "invalid_task_result",
                "detail": "Результат задачи недоступен.",
            },
            status=status.HTTP_502_BAD_GATEWAY,
        )


class SnapshotTaskCreateView(TaskAPIView):
    http_method_names = ("post", "options")
    # Здесь проверяются параметры задачи, а не экземпляр Django Model.
    serializer_class = SnapshotTaskRequestSerializer  # type: ignore[assignment]

    def post(self, request: Request, *args: object, **kwargs: str) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        task = collect_snapshot.apply_async(kwargs=serializer.validated_data)
        return Response({"task_id": task.id}, status=status.HTTP_202_ACCEPTED)


class TaskStatusView(TaskAPIView):
    http_method_names = ("get", "head", "options")
    # UUID задачи не является экземпляром Django Model.
    serializer_class = TaskIdentifierSerializer  # type: ignore[assignment]

    def get(self, request: Request, *args: object, **kwargs: str) -> Response:
        serializer = self.get_serializer(data={"task_id": kwargs["task_id"]})
        serializer.is_valid(raise_exception=True)
        task_id = str(serializer.validated_data["task_id"])
        try:
            task: AsyncResult[object] = AsyncResult(task_id, app=celery_app)
            state = task.state
            result = task.result if state == "SUCCESS" else None
        except (ValueError, TypeError):
            return self.service_unavailable()

        try:
            json.dumps(result, allow_nan=False)
        except (ValueError, TypeError):
            return self.invalid_task_result()
        data = {"task_id": task_id, "state": state, "result": result}
        if state == "PENDING":
            data["detail"] = (
                "Задача ожидает выполнения, ID неизвестен или результат уже удален."
            )
        elif state == "RETRY":
            data["detail"] = "Задача ожидает повторного выполнения."
        elif state == "FAILURE":
            data.update(code="task_failed", detail="Не удалось выполнить задачу.")
        return Response(data)
