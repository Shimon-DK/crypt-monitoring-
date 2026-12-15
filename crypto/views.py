from __future__ import annotations

import json
from collections.abc import Sequence
from typing import TYPE_CHECKING, ClassVar, cast

from celery.result import AsyncResult
from django.contrib.auth.models import User
from django.db.models import Model, QuerySet
from django.utils.cache import patch_cache_control
from django.utils.decorators import method_decorator
from django.views.decorators.cache import cache_page
from django.views.decorators.vary import vary_on_headers
from drf_spectacular.utils import OpenApiResponse, extend_schema, extend_schema_view
from kombu.exceptions import DecodeError, OperationalError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import (
    AuthenticationFailed,
    ErrorDetail,
    NotAuthenticated,
    ValidationError,
)
from rest_framework.filters import SearchFilter
from rest_framework.generics import GenericAPIView
from rest_framework.mixins import ListModelMixin
from rest_framework.permissions import (
    AllowAny,
    BasePermission,
    IsAdminUser,
    IsAuthenticated,
)
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework.views import APIView
from rest_framework.viewsets import GenericViewSet, ReadOnlyModelViewSet
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken
from rest_framework_simplejwt.serializers import (
    TokenObtainPairSerializer,
    TokenRefreshSerializer,
)
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from config import celery_app
from provider_factory import create_exchange_provider
from providers import ProviderUnavailableError

from . import analytics_cache, schema, services
from .exceptions import error_response, format_error
from .filters import CoinPriceFilterSet, SnapshotOrderingFilter
from .models import CoinPrice, Portfolio, Snapshot, WatchlistItem
from .pagination import CoinHistoryCursorPagination, PortfolioPageNumberPagination
from .permissions import IsAdminOrReadOnly
from .portfolio_service import (
    BalanceAmountOverflowError,
    BalanceNotInitializedError,
    InsufficientBalanceError,
    InsufficientPositionAmountError,
    InvalidMarketPriceError,
    InvalidPortfolioInputError,
    MarketPriceNotFoundError,
    PortfolioPositionNotFoundError,
    PortfolioService,
)
from .serializers import (
    CoinHistorySerializer,
    CoinPriceSerializer,
    MarketStatsSerializer,
    PortfolioBuyRequestSerializer,
    PortfolioBuyResponseSerializer,
    PortfolioPositionResponseSerializer,
    PortfolioSellRequestSerializer,
    PortfolioSellResponseSerializer,
    PortfolioSummaryResponseSerializer,
    SnapshotDetailSerializer,
    SnapshotListSerializer,
    SnapshotTaskRequestSerializer,
    TaskIdentifierSerializer,
    UserTokenRefreshSerializer,
    WatchlistItemSerializer,
)
from .snapshot_cache import (
    DETAIL_RENDERED,
    REVISION_HEADER,
    REVISION_META,
    snapshot_revision,
)
from .tasks import collect_snapshot

if TYPE_CHECKING:
    from rest_framework.generics import BaseFilterProtocol


@extend_schema(
    responses={
        200: TokenObtainPairSerializer,
        400: schema.VALIDATION_ERROR,
        **schema.PUBLIC_ERRORS,
    }
)
class APITokenObtainPairView(TokenObtainPairView):
    pass


@extend_schema(
    request=TokenRefreshSerializer,
    responses={
        200: TokenRefreshSerializer,
        400: schema.VALIDATION_ERROR,
        **schema.PUBLIC_ERRORS,
    },
)
class APITokenRefreshView(TokenRefreshView):
    serializer_class = UserTokenRefreshSerializer


class MarketStatsView(GenericAPIView[Model]):
    permission_classes = (AllowAny,)
    http_method_names = ("get", "head", "options")
    # DRF допускает немодельный Serializer; generic в stubs ограничен Model.
    serializer_class = MarketStatsSerializer  # type: ignore[assignment]

    @extend_schema(
        summary="Агрегаты последнего снимка",
        description="Минимальная, максимальная и средняя цена и общая капитализация. "
        "Если данных нет, значения равны null.",
        tags=["Аналитика"],
        responses={200: MarketStatsSerializer, **schema.PUBLIC_ERRORS},
        examples=[schema.MARKET_STATS_EXAMPLE],
    )
    def get(self, request: Request, *args: object, **kwargs: str) -> Response:
        return Response(analytics_cache.get_analytics()["market_stats"])


class TopMoversView(APIView):
    permission_classes = (AllowAny,)
    http_method_names = ("get", "head", "options")

    @extend_schema(
        summary="Лидеры изменения цены",
        description="До 10 монет последнего снимка по убыванию change_24h. "
        "При отсутствии данных возвращается пустой список.",
        tags=["Аналитика"],
        responses={200: CoinPriceSerializer(many=True), **schema.PUBLIC_ERRORS},
        examples=[schema.COIN_EXAMPLE],
    )
    def get(self, request: Request, *args: object, **kwargs: str) -> Response:
        return Response(analytics_cache.get_analytics()["top_movers"])


class VolumeLeadersView(APIView):
    permission_classes = (AllowAny,)
    http_method_names = ("get", "head", "options")

    @extend_schema(
        summary="Лидеры торгового объема",
        description="До 10 монет последнего снимка по убыванию total_volume. "
        "При отсутствии данных возвращается пустой список.",
        tags=["Аналитика"],
        responses={200: CoinPriceSerializer(many=True), **schema.PUBLIC_ERRORS},
        examples=[schema.COIN_EXAMPLE],
    )
    def get(self, request: Request, *args: object, **kwargs: str) -> Response:
        return Response(analytics_cache.get_analytics()["volume_leaders"])


@extend_schema_view(
    list=extend_schema(
        summary="Список снимков рынка",
        description="Публичный список от новых снимков к старым. "
        "По 10 записей на страницу. Запись через API запрещена. "
        "total_market_cap для сортировки вычисляется как сумма капитализаций монет; "
        "для пустого снимка это 0.",
        tags=["Снимки"],
        parameters=[schema.SNAPSHOT_ORDERING],
        responses={
            200: SnapshotListSerializer(many=True),
            **schema.PUBLIC_ERRORS,
            404: OpenApiResponse(
                schema.ErrorSerializer, description="Страница не найдена."
            ),
        },
        examples=[schema.SNAPSHOT_LIST_EXAMPLE],
    ),
    retrieve=extend_schema(
        summary="Снимок рынка с ценами",
        description="Публичное чтение снимка и связанных цен. "
        "Создание, изменение и удаление снимков через API запрещены даже staff.",
        tags=["Снимки"],
        responses={
            200: SnapshotDetailSerializer,
            404: schema.NOT_FOUND,
            **schema.PUBLIC_ERRORS,
        },
        examples=[schema.SNAPSHOT_DETAIL_EXAMPLE],
    ),
)
class SnapshotViewSet(ReadOnlyModelViewSet[Snapshot]):
    permission_classes = (AllowAny,)
    http_method_names = ["get", "head", "options"]
    queryset = Snapshot.objects.order_by("-created_at", "-id")
    filter_backends = [SnapshotOrderingFilter]
    ordering_fields = ("created_at", "total_market_cap")
    ordering = ("-created_at", "-id")

    @method_decorator(snapshot_revision)
    @method_decorator(
        cache_page(60 * 60, cache="analytics", key_prefix="snapshot-detail:v1")
    )
    @method_decorator(vary_on_headers(REVISION_HEADER))
    def retrieve(self, request: Request, *args: object, **kwargs: str) -> Response:
        request.META[DETAIL_RENDERED] = True
        response = super().retrieve(request, *args, **kwargs)
        if (
            not request.META[REVISION_META]
            or request.accepted_renderer.format != "json"
        ):
            # HTML содержит пользователя и CSRF; при сбое ревизии кеш недоступен.
            patch_cache_control(response, no_store=True)
        return response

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


@extend_schema_view(
    list=extend_schema(
        summary="История цен монет",
        description="Публичная история от старых записей к новым, по 10 на страницу. "
        "Курсор учитывает время снимка, snapshot_id и id монеты. "
        "Ответ содержит next, previous и results без count. "
        "Поиск search проверяет symbol и name без учета регистра. "
        "min_price не должен превышать max_price. "
        "Каждый параметр границы передается только один раз.",
        tags=["Монеты"],
        parameters=schema.HISTORY_PARAMETERS,
        responses={
            200: CoinHistorySerializer(many=True),
            400: schema.VALIDATION_ERROR,
            404: schema.NOT_FOUND,
            **schema.PUBLIC_ERRORS,
        },
        examples=[schema.HISTORY_EXAMPLE],
    ),
)
class CoinHistoryViewSet(ListModelMixin, GenericViewSet[CoinPrice]):
    http_method_names = ["get", "head", "options"]
    serializer_class = CoinHistorySerializer
    # DRF разрешает пути из настроек в классы бэкендов при чтении api_settings.
    filter_backends = [
        *cast(
            "Sequence[type[BaseFilterProtocol[CoinPrice]]]",
            api_settings.DEFAULT_FILTER_BACKENDS,
        ),
        SearchFilter,
    ]
    filterset_class = CoinPriceFilterSet
    search_fields = ("symbol", "name")
    pagination_class = CoinHistoryCursorPagination
    queryset = CoinPrice.objects.select_related("snapshot").order_by(
        "snapshot__created_at", "snapshot_id", "id"
    )


@extend_schema_view(
    list=extend_schema(
        summary="Личный список отслеживания",
        description="JWT обязателен. Возвращаются только собственные записи, "
        "включая запросы от staff. По 10 записей на страницу.",
        tags=["Watchlist"],
        responses={
            200: schema.WatchlistResponseSerializer(many=True),
            404: schema.NOT_FOUND,
            **schema.AUTHENTICATED_ERRORS,
        },
        examples=[schema.WATCHLIST_EXAMPLE],
    ),
)
class WatchlistViewSet(ListModelMixin, GenericViewSet[WatchlistItem]):
    filter_backends = ()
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

    @extend_schema(
        summary="Добавить монету в личный watchlist",
        description="JWT обязателен. Владельцем становится текущий пользователь. "
        "Символ проверяется у настроенного провайдера; повторное добавление дает 409.",
        tags=["Watchlist"],
        request=schema.WatchlistCreateSerializer,
        responses={
            201: schema.WatchlistResponseSerializer,
            **schema.AUTHENTICATED_ERRORS,
            400: OpenApiResponse(
                schema.ErrorSerializer, description="Неверный или неизвестный символ."
            ),
            409: OpenApiResponse(
                schema.ErrorSerializer, description="Монета уже добавлена."
            ),
            503: OpenApiResponse(
                schema.ErrorSerializer, description="Провайдер временно недоступен."
            ),
        },
        examples=[schema.WATCHLIST_CREATE_EXAMPLE, schema.WATCHLIST_EXAMPLE],
    )
    def create(self, request: Request, *args: object, **kwargs: str) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        item = services.add_watchlist_item(
            user=cast(User, request.user),
            symbol=serializer.validated_data["symbol"],
            provider=create_exchange_provider(),
        )
        return Response(self.get_serializer(item).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary="Удалить собственную запись watchlist",
        description="JWT обязателен. Чужой и отсутствующий ID дают одинаковый 404. "
        "Успех возвращает 204 без тела; повторное удаление дает 404.",
        tags=["Watchlist"],
        parameters=[schema.WATCHLIST_ID],
        request=None,
        responses={
            204: OpenApiResponse(description="Запись удалена, тело отсутствует."),
            404: schema.NOT_FOUND,
            **schema.AUTHENTICATED_ERRORS,
        },
    )
    def destroy(self, request: Request, *args: object, **kwargs: str) -> Response:
        services.remove_watchlist_item(
            user=cast(User, request.user), item_id=kwargs["pk"]
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    def handle_exception(self, exc: Exception) -> Response:
        if isinstance(exc, ValidationError):
            return error_response(
                "Передайте JSON-объект с полем symbol. " + format_error(exc.detail),
                "invalid_symbol",
                status.HTTP_400_BAD_REQUEST,
            )
        for error_class, (code, response_status) in self.error_responses.items():
            if isinstance(exc, error_class):
                detail = str(exc)
                if isinstance(exc, ProviderUnavailableError):
                    detail = "Провайдер временно недоступен. Повторите запрос позже."
                return error_response(detail, code, response_status)
        return super().handle_exception(exc)


@extend_schema_view(
    list=extend_schema(
        summary="Личный портфель",
        description=(
            "JWT обязателен. Возвращаются только собственные позиции, по 10 на "
            "страницу. Оценка использует последний снимок; позиции без цены "
            "остаются в списке с null в текущих показателях. Денежные значения "
            "возвращаются строками Decimal."
        ),
        tags=["Портфель"],
        responses={
            200: PortfolioPositionResponseSerializer(many=True),
            404: schema.NOT_FOUND,
            **schema.AUTHENTICATED_ERRORS,
        },
        examples=[schema.PORTFOLIO_POSITION_EXAMPLE],
    ),
)
class PortfolioViewSet(GenericViewSet[Portfolio]):
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAuthenticated]
    http_method_names = ["get", "post", "head", "options"]
    filter_backends = ()
    pagination_class = PortfolioPageNumberPagination
    # GenericAPIView stubs assume a model serializer for GenericViewSet[Portfolio].
    serializer_class = PortfolioPositionResponseSerializer  # type: ignore[assignment]
    queryset = Portfolio.objects.none()

    error_responses: ClassVar[dict[type[Exception], tuple[str, int]]] = {
        InvalidPortfolioInputError: (
            "validation_error",
            status.HTTP_400_BAD_REQUEST,
        ),
        PortfolioPositionNotFoundError: (
            "portfolio_position_not_found",
            status.HTTP_404_NOT_FOUND,
        ),
        InsufficientBalanceError: (
            "insufficient_balance",
            status.HTTP_409_CONFLICT,
        ),
        InsufficientPositionAmountError: (
            "insufficient_position_amount",
            status.HTTP_409_CONFLICT,
        ),
        BalanceNotInitializedError: (
            "balance_not_initialized",
            status.HTTP_409_CONFLICT,
        ),
        MarketPriceNotFoundError: (
            "market_price_unavailable",
            status.HTTP_409_CONFLICT,
        ),
        InvalidMarketPriceError: (
            "market_price_unavailable",
            status.HTTP_409_CONFLICT,
        ),
        BalanceAmountOverflowError: (
            "balance_amount_overflow",
            status.HTTP_409_CONFLICT,
        ),
    }

    def get_queryset(self) -> QuerySet[Portfolio]:
        return Portfolio.objects.filter(user=cast(User, self.request.user))

    def list(self, request: Request, *args: object, **kwargs: str) -> Response:
        pagination = self.paginator
        if not isinstance(pagination, PortfolioPageNumberPagination):
            raise RuntimeError("Для портфеля требуется PageNumberPagination")
        count = PortfolioService.count_positions(user=cast(User, request.user))
        limit, offset = pagination.get_page_window(request, count)
        page = PortfolioService.list_positions(
            user=cast(User, request.user),
            limit=limit,
            offset=offset,
            count=count,
        )
        serializer = PortfolioPositionResponseSerializer(
            instance=page["results"],  # type: ignore[arg-type]
            many=True,
        )
        return pagination.get_paginated_response(serializer.data)

    @extend_schema(
        summary="Купить монету",
        description=(
            "Списывает стоимость сделки с баланса текущего пользователя и создает "
            "позицию. Владелец передается только из JWT. Денежные значения — "
            "строки Decimal без округления до центов."
        ),
        tags=["Портфель"],
        request=PortfolioBuyRequestSerializer,
        responses={
            201: PortfolioBuyResponseSerializer,
            400: schema.VALIDATION_ERROR,
            **schema.PORTFOLIO_ERRORS,
            **schema.AUTHENTICATED_ERRORS,
        },
        examples=[schema.PORTFOLIO_BUY_REQUEST_EXAMPLE, schema.PORTFOLIO_BUY_EXAMPLE],
    )
    @action(detail=False, methods=["post"], url_path="buy")
    def buy(self, request: Request, *args: object, **kwargs: str) -> Response:
        serializer = PortfolioBuyRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = PortfolioService.buy(
            user=cast(User, request.user),
            symbol=serializer.validated_data["symbol"],
            amount=serializer.validated_data["amount"],
        )
        response_serializer = PortfolioBuyResponseSerializer(instance=result)
        return Response(response_serializer.data, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary="Продать позицию",
        description=(
            "Продает заданное количество из собственной позиции. Чужой и "
            "несуществующий ID дают одинаковый 404. При полной продаже "
            "remaining_amount равен null. Денежные значения — строки Decimal."
        ),
        tags=["Портфель"],
        request=PortfolioSellRequestSerializer,
        responses={
            200: PortfolioSellResponseSerializer,
            400: schema.VALIDATION_ERROR,
            **schema.PORTFOLIO_ERRORS,
            **schema.AUTHENTICATED_ERRORS,
        },
        examples=[
            schema.PORTFOLIO_SELL_REQUEST_EXAMPLE,
            schema.PORTFOLIO_SELL_EXAMPLE,
        ],
    )
    @action(detail=False, methods=["post"], url_path="sell")
    def sell(self, request: Request, *args: object, **kwargs: str) -> Response:
        serializer = PortfolioSellRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = PortfolioService.sell(
            user=cast(User, request.user),
            position_id=serializer.validated_data["position_id"],
            amount=serializer.validated_data["amount"],
        )
        response_serializer = PortfolioSellResponseSerializer(instance=result)
        return Response(response_serializer.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Сводка портфеля",
        description=(
            "Считает показатели по всему портфелю текущего пользователя. Если "
            "хотя бы одна позиция не оценена последним снимком, holdings_value, "
            "total_value и unrealized_profit_loss равны null."
        ),
        tags=["Портфель"],
        responses={
            200: PortfolioSummaryResponseSerializer,
            409: schema.PORTFOLIO_ERRORS[409],
            **schema.AUTHENTICATED_ERRORS,
        },
        examples=[schema.PORTFOLIO_SUMMARY_EXAMPLE],
    )
    @action(detail=False, methods=["get"], url_path="summary")
    def summary(self, request: Request, *args: object, **kwargs: str) -> Response:
        result = PortfolioService.summary(user=cast(User, request.user))
        serializer = PortfolioSummaryResponseSerializer(instance=result)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def handle_exception(self, exc: Exception) -> Response:
        for error_class, (code, response_status) in self.error_responses.items():
            if isinstance(exc, error_class):
                return error_response(str(exc), code, response_status)
        return super().handle_exception(exc)


class TaskStaffPermission(IsAdminUser):
    message = "Управление задачами доступно только сотрудникам."


class TaskAPIView(GenericAPIView[Model]):
    authentication_classes = (JWTAuthentication,)
    permission_classes: tuple[type[BasePermission], ...] = (TaskStaffPermission,)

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
        if isinstance(exc, (NotAuthenticated, AuthenticationFailed)) and not isinstance(
            exc, InvalidToken
        ):
            if isinstance(exc, NotAuthenticated):
                message = "Для доступа требуется авторизация по JWT."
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
        return error_response(
            "Сервис фоновых задач временно недоступен.",
            "task_service_unavailable",
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    def invalid_task_result(self) -> Response:
        return error_response(
            "Результат задачи недоступен.",
            "invalid_task_result",
            status.HTTP_502_BAD_GATEWAY,
        )


class SnapshotTaskCreateView(TaskAPIView):
    permission_classes = (IsAdminOrReadOnly,)
    http_method_names = ("post", "options")
    # Здесь проверяются параметры задачи, а не экземпляр Django Model.
    serializer_class = SnapshotTaskRequestSerializer  # type: ignore[assignment]

    @extend_schema(
        summary="Поставить сбор снимка в очередь Celery",
        description="Требуются JWT и is_staff. Возвращает 202 с task_id, "
        "не ожидая завершения задачи. По умолчанию source=cmc, top=3. "
        "Неизвестные поля и повторяющиеся параметры формы отклоняются.",
        tags=["Задачи"],
        request=SnapshotTaskRequestSerializer,
        responses={
            202: schema.TaskCreatedSerializer,
            400: schema.VALIDATION_ERROR,
            **schema.STAFF_ERRORS,
        },
        examples=[schema.TASK_REQUEST_EXAMPLE, schema.TASK_CREATED_EXAMPLE],
    )
    def post(self, request: Request, *args: object, **kwargs: str) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        task = collect_snapshot.apply_async(kwargs=serializer.validated_data)
        return Response({"task_id": task.id}, status=status.HTTP_202_ACCEPTED)


class TaskStatusView(TaskAPIView):
    http_method_names = ("get", "head", "options")
    # UUID задачи не является экземпляром Django Model.
    serializer_class = TaskIdentifierSerializer  # type: ignore[assignment]

    @extend_schema(
        summary="Состояние фоновой задачи",
        description="Требуются JWT и is_staff. result читается только для SUCCESS. "
        "PENDING не отличает ожидание от неизвестного ID или удаленного результата. "
        "FAILURE возвращает 200 с безопасным сообщением без внутренних данных ошибки.",
        tags=["Задачи"],
        parameters=[schema.TASK_ID],
        request=None,
        responses={
            200: schema.TaskStatusSerializer,
            400: schema.VALIDATION_ERROR,
            502: OpenApiResponse(
                schema.ErrorSerializer, description="Некорректный результат задачи."
            ),
            **schema.STAFF_ERRORS,
        },
        examples=schema.TASK_STATUS_EXAMPLES,
    )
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
