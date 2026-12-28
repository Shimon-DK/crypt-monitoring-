"""Артефакты воспроизведения SQL; параметры хранятся отдельно от текста."""

import json
import re
from datetime import datetime
from decimal import Decimal

APPLICATION_TABLE = re.compile(
    r"\bcrypto_(?:snapshot|coinprice|portfolio|balance|watchlistitem)\b",
    re.IGNORECASE,
)
MARKET_TABLES = ("crypto_snapshot", "crypto_coinprice")
TRADE_TABLES = ("crypto_balance", "crypto_portfolio")


def encode_param(value):
    if isinstance(value, datetime):
        return {"datetime": value.isoformat()}
    if isinstance(value, Decimal):
        return {"decimal": str(value)}
    if isinstance(value, (tuple, list)):
        return [encode_param(item) for item in value]
    if isinstance(value, dict):
        return {key: encode_param(item) for key, item in value.items()}
    if value is None or isinstance(value, (bool, str, int, float)):
        return value
    raise TypeError(f"Тип SQL-параметра не поддерживается: {type(value).__name__}")


def decode_param(value):
    if isinstance(value, dict):
        if set(value) == {"datetime"}:
            return datetime.fromisoformat(value["datetime"])
        if set(value) == {"decimal"}:
            return Decimal(value["decimal"])
        return {key: decode_param(item) for key, item in value.items()}
    if isinstance(value, list):
        return [decode_param(item) for item in value]
    return value


def write_json(path, data):
    with path.open("x", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2, allow_nan=False)
        file.write("\n")


def sequence_state(connection):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT sequencename FROM pg_catalog.pg_sequences "
            "WHERE schemaname = 'public' ORDER BY sequencename"
        )
        sequences = [name for (name,) in cursor.fetchall()]
        state = {}
        for name in sequences:
            quoted = connection.ops.quote_name(name)
            cursor.execute(f"SELECT last_value, is_called FROM public.{quoted}")
            state[name] = list(cursor.fetchone())
    return state


def table_state(connection, tables):
    with connection.cursor() as cursor:
        state = {}
        for name in tables:
            table = connection.ops.quote_name(name)
            cursor.execute(
                "SELECT md5(string_agg(md5(to_jsonb(row_data)::text), "
                "',' ORDER BY row_data.id)) "
                f"FROM public.{table} AS row_data"
            )
            state[name] = cursor.fetchone()[0]
    return state
