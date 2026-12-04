"""Описание OpenAPI без изменения рабочих сериализаторов и поведения API."""

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiExample, OpenApiParameter, OpenApiResponse
from rest_framework import serializers


class ErrorSerializer(serializers.Serializer[dict[str, object]]):
    error = serializers.CharField(
        help_text="Понятное сообщение; ошибки валидации содержат имена полей."
    )
    code = serializers.CharField()


class WatchlistCreateSerializer(serializers.Serializer[dict[str, str]]):
    symbol = serializers.CharField(
        help_text="Символ монеты; пробелы по краям удаляются, "
        "регистр становится верхним."
    )


class WatchlistResponseSerializer(serializers.Serializer[dict[str, object]]):
    id = serializers.IntegerField()
    symbol = serializers.CharField()


class TaskCreatedSerializer(serializers.Serializer[dict[str, str]]):
    task_id = serializers.UUIDField()


class TaskStatusSerializer(serializers.Serializer[dict[str, object]]):
    task_id = serializers.UUIDField()
    state = serializers.CharField()
    result = serializers.JSONField(
        allow_null=True,
        help_text="JSON-результат только для SUCCESS; в остальных состояниях null.",
    )
    detail = serializers.CharField(required=False)
    code = serializers.CharField(required=False)


PUBLIC_ERRORS = {
    500: OpenApiResponse(
        ErrorSerializer,
        description="Внутренняя ошибка сервера без технических подробностей.",
        examples=[
            OpenApiExample(
                "Внутренняя ошибка",
                value={
                    "error": "Внутренняя ошибка сервера.",
                    "code": "internal_server_error",
                },
            )
        ],
    ),
    401: OpenApiResponse(
        ErrorSerializer, description="Переданные учетные данные неверны."
    ),
    429: OpenApiResponse(
        ErrorSerializer,
        description="Лимит запросов исчерпан. См. заголовок Retry-After.",
    ),
}
AUTHENTICATED_ERRORS = {
    **PUBLIC_ERRORS,
    401: OpenApiResponse(
        ErrorSerializer, description="Требуется действующий JWT access."
    ),
}
STAFF_ERRORS = {
    **AUTHENTICATED_ERRORS,
    403: OpenApiResponse(
        ErrorSerializer, description="Требуется пользователь с is_staff."
    ),
    503: OpenApiResponse(
        ErrorSerializer, description="Сервис фоновых задач недоступен."
    ),
}
VALIDATION_ERROR = OpenApiResponse(
    ErrorSerializer,
    description="Ошибки полей запроса или несовместимые параметры. "
    "Поле и сообщение находятся в строке error; code=validation_error.",
    examples=[
        OpenApiExample(
            "Ошибка границы цены",
            value={
                "error": "min_price: Введите конечное число.",
                "code": "validation_error",
            },
        )
    ],
)
NOT_FOUND = OpenApiResponse(ErrorSerializer, description="Запись не найдена.")

HISTORY_PARAMETERS = [
    OpenApiParameter(
        "symbol",
        OpenApiTypes.STR,
        description="Точное совпадение без учета регистра. "
        "Без символа возвращается вся история.",
        examples=[OpenApiExample("Bitcoin", value="BTC")],
    ),
    OpenApiParameter(
        "min_price",
        {"type": "number", "minimum": 0},
        description="Нижняя включительная граница цены, конечное число от 0.",
        examples=[OpenApiExample("Нижняя граница", value=0)],
    ),
    OpenApiParameter(
        "max_price",
        {"type": "number", "minimum": 0},
        description="Верхняя включительная граница цены, не меньше min_price.",
        examples=[OpenApiExample("Верхняя граница", value=1000)],
    ),
]
SNAPSHOT_ORDERING = OpenApiParameter(
    "ordering",
    OpenApiTypes.STR,
    description="Поля created_at и total_market_cap, через запятую. "
    "Префикс - задает убывание; total_market_cap вычисляется как сумма "
    "prices.market_cap (0 для пустого снимка). ID стабилизирует равные значения.",
    examples=[OpenApiExample("По капитализации", value="-total_market_cap")],
)
WATCHLIST_ID = OpenApiParameter(
    "id",
    OpenApiTypes.INT,
    OpenApiParameter.PATH,
    description="ID собственной записи watchlist.",
)
TASK_ID = OpenApiParameter(
    "task_id",
    OpenApiTypes.UUID,
    OpenApiParameter.PATH,
    description="UUID, полученный при запуске фоновой задачи.",
)

COIN = {
    "id": 1,
    "name": "Bitcoin",
    "symbol": "BTC",
    "price": 100.0,
    "change_24h": 2.5,
    "total_volume": 1000.0,
    "market_cap": 10000.0,
}
SNAPSHOT = {"id": 1, "created_at": "2026-10-01T12:00:00Z"}
SNAPSHOT_LIST_EXAMPLE = OpenApiExample(
    "Снимок рынка", value=SNAPSHOT, response_only=True
)
SNAPSHOT_DETAIL_EXAMPLE = OpenApiExample(
    "Снимок с ценами", value={**SNAPSHOT, "prices": [COIN]}, response_only=True
)
HISTORY_EXAMPLE = OpenApiExample(
    "История Bitcoin",
    value={**COIN, "snapshot": 1, "created_at": SNAPSHOT["created_at"]},
    response_only=True,
)
WATCHLIST_EXAMPLE = OpenApiExample(
    "Монета в watchlist", value={"id": 1, "symbol": "BTC"}, response_only=True
)
WATCHLIST_CREATE_EXAMPLE = OpenApiExample(
    "Добавить Bitcoin", value={"symbol": "BTC"}, request_only=True
)
PORTFOLIO_POSITION = {
    "id": 7,
    "symbol": "BTC",
    "amount": "0.500000000000000000",
    "buy_price": "60000.000000000000",
    "bought_at": "2026-10-01T12:00:00Z",
    "current_price": "62000.000000000000",
    "current_value": "31000.000000000000000000000000000000",
    "unrealized_profit_loss": "1000.000000000000000000000000000000",
}
PORTFOLIO_POSITION_EXAMPLE = OpenApiExample(
    "Позиция портфеля",
    value=PORTFOLIO_POSITION,
    response_only=True,
)
PORTFOLIO_BUY_REQUEST_EXAMPLE = OpenApiExample(
    "Покупка Bitcoin",
    value={"symbol": "BTC", "amount": "0.500000000000000000"},
    request_only=True,
)
PORTFOLIO_BUY_EXAMPLE = OpenApiExample(
    "Покупка выполнена",
    value={
        "position": {
            "id": 7,
            "symbol": "BTC",
            "amount": "0.500000000000000000",
            "buy_price": "62000.000000000000",
            "bought_at": "2026-10-01T12:00:00Z",
        },
        "price": "62000.000000000000",
        "spent": "31000.000000000000000000000000000000",
        "balance": "69000.000000000000000000000000000000",
    },
    response_only=True,
)
PORTFOLIO_SELL_REQUEST_EXAMPLE = OpenApiExample(
    "Продажа Bitcoin",
    value={"position_id": 7, "amount": "0.250000000000000000"},
    request_only=True,
)
PORTFOLIO_SELL_EXAMPLE = OpenApiExample(
    "Продажа выполнена",
    value={
        "position_id": 7,
        "amount_sold": "0.250000000000000000",
        "price": "62000.000000000000",
        "proceeds": "15500.000000000000000000000000000000",
        "remaining_amount": "0.250000000000000000",
        "balance": "84500.000000000000000000000000000000",
    },
    response_only=True,
)
PORTFOLIO_SUMMARY_EXAMPLE = OpenApiExample(
    "Сводка портфеля",
    value={
        "cash_balance": "69000.000000000000000000000000000000",
        "cost_basis": "30000.000000000000000000000000000000",
        "holdings_value": "31000.000000000000000000000000000000",
        "total_value": "100000.000000000000000000000000000000",
        "unrealized_profit_loss": "1000.000000000000000000000000000000",
        "unpriced_positions": 0,
    },
    response_only=True,
)
PORTFOLIO_ERRORS = {
    400: OpenApiResponse(
        ErrorSerializer,
        description="Неверные поля запроса; code=validation_error.",
    ),
    404: OpenApiResponse(
        ErrorSerializer,
        description="Позиция не найдена у текущего пользователя.",
    ),
    409: OpenApiResponse(
        ErrorSerializer,
        description=(
            "Операция невозможна: баланс, доступное количество или актуальная "
            "цена недоступны либо баланс не вмещает результат сделки."
        ),
    ),
}
TASK_REQUEST_EXAMPLE = OpenApiExample(
    "Сбор трех монет", value={"source": "coingecko", "top": 3}, request_only=True
)
TASK_UUID = "00000000-0000-4000-8000-000000000001"
TASK_CREATED_EXAMPLE = OpenApiExample(
    "Задача принята",
    value={"task_id": TASK_UUID},
    response_only=True,
    status_codes=["202"],
)
TASK_STATUS_EXAMPLES = [
    OpenApiExample(
        "Ожидание",
        value={
            "task_id": TASK_UUID,
            "state": "PENDING",
            "result": None,
            "detail": "Задача ожидает выполнения, "
            "ID неизвестен или результат уже удален.",
        },
        response_only=True,
    ),
    OpenApiExample(
        "Снимок сохранен",
        value={
            "task_id": TASK_UUID,
            "state": "SUCCESS",
            "result": {"snapshot_id": 1, "coins_count": 3},
        },
        response_only=True,
    ),
    OpenApiExample(
        "Сбор уже выполняется",
        value={
            "task_id": TASK_UUID,
            "state": "SUCCESS",
            "result": {"status": "skipped", "reason": "collection_in_progress"},
        },
        response_only=True,
    ),
    OpenApiExample(
        "Повторная попытка",
        value={
            "task_id": TASK_UUID,
            "state": "RETRY",
            "result": None,
            "detail": "Задача ожидает повторного выполнения.",
        },
        response_only=True,
    ),
    OpenApiExample(
        "Сбой задачи",
        value={
            "task_id": TASK_UUID,
            "state": "FAILURE",
            "result": None,
            "code": "task_failed",
            "detail": "Не удалось выполнить задачу.",
        },
        response_only=True,
    ),
]
COIN_EXAMPLE = OpenApiExample("Цена монеты", value=COIN, response_only=True)
MARKET_STATS_EXAMPLE = OpenApiExample(
    "Агрегаты последнего снимка",
    value={
        "min_price": 100.0,
        "max_price": 100.0,
        "avg_price": 100.0,
        "total_market_cap": 10000.0,
    },
    response_only=True,
)
