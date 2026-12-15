"""Структурированные события приложения. Произвольные поля LogRecord не экспортируем."""

import logging
import re
from datetime import UTC, datetime

from structlog.contextvars import get_contextvars
from structlog.processors import JSONRenderer

logger = logging.getLogger("crypto.events")
_render = JSONRenderer(ensure_ascii=False)

_MESSAGES = {
    "buy_coin": "Монеты куплены",
    "buy_rejected": "Недостаточно средств для покупки",
    "sell_position": "Позиция продана полностью или частично",
    "sell_rejected": "Недостаточно монет для продажи",
    "validate_symbol": "Запрошена проверка символа",
    "symbol_unknown": "Символ не найден",
    "provider_error": "Ошибка проверки символа у провайдера",
    "snapshot_started": "Сбор снимка начат",
    "snapshot_completed": "Сбор снимка завершён",
    "snapshot_skipped": "Сбор пропущен из-за занятой блокировки",
    "snapshot_retry": "Назначена повторная попытка сбора",
    "snapshot_failed": "Сбор снимка завершился ошибкой",
    "api_error": "Ошибка обработки запроса API",
    "buy_failed": "Ошибка выполнения покупки",
    "sell_failed": "Ошибка выполнения продажи",
}


def log_event(
    level: int,
    event: str,
    *,
    user_id: int | None = None,
    symbol: str | None = None,
    provider: str | None = None,
    task_id: str | None = None,
) -> None:
    fields: dict[str, int | str] = {}
    if isinstance(user_id, int):
        fields["user_id"] = user_id
    if symbol and re.fullmatch(r"[A-Z0-9][A-Z0-9._-]{0,19}", symbol):
        fields["symbol"] = symbol
    if provider is not None:
        fields["provider"] = provider if provider in ("coingecko", "cmc") else "other"
    if isinstance(task_id, str) and re.fullmatch(r"[a-fA-F0-9-]{32,36}", task_id):
        fields["task_id"] = task_id
    logger.log(level, event, extra={"event_fields": fields})


class EventFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # Из CRYPT-11 берём только факт ошибки. Диагностика остаётся в его console.
        api = record.name != "crypto.events"
        event = record.msg
        fields = getattr(record, "event_fields", {})
        if api:
            context = get_contextvars()
            action = context.get("api_action") or ""
            event = {"buy": "buy_failed", "sell": "sell_failed"}.get(
                action, "api_error"
            )
            user_id = context.get("api_user_id")
            fields = {"user_id": user_id} if isinstance(user_id, int) else {}
        data: dict[str, str | int] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": "crypto.api.errors" if api else "crypto.events",
            "event": event,
            "message": _MESSAGES[event],
        }
        for name in ("user_id", "symbol", "provider", "task_id"):
            if name in fields:
                data[name] = fields[name]
        rendered = _render(None, record.levelname, data)
        return rendered if isinstance(rendered, str) else rendered.decode()
