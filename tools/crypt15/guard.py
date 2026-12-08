"""Проверки области работы для стенда CRYPT-15."""

import hashlib
import os
import re
from hmac import compare_digest
from urllib.parse import urlsplit


def required(name):
    value = os.environ.get(name)
    if not value:
        raise ValueError(f"Требуется {name}.")
    return value


def validate_endpoints(database, cache_urls):
    name = database["NAME"]
    host = database["HOST"]
    if not re.fullmatch(r"crypt15_[a-z0-9_]{1,48}", name):
        raise ValueError("Требуется именная тестовая БД crypt15_*.")
    if not re.fullmatch(r"crypt15-[a-z0-9-]+", host):
        raise ValueError("Требуется внутренний адрес PostgreSQL crypt15-*.")
    for location, logical_db in zip(cache_urls, (3, 4), strict=True):
        url = urlsplit(location)
        if (
            url.scheme != "redis"
            or not re.fullmatch(r"crypt15-[a-z0-9-]+", url.hostname or "")
            or url.path != f"/{logical_db}"
            or url.query
            or url.fragment
        ):
            raise ValueError("Требуется внутренний Redis crypt15-* с DB 3 и 4.")


def require_owned(connection, mode):
    """Проверить маркер, установленный владельцем прямо в целевой БД."""
    database = connection.settings_dict
    expected_mode = {"source": "source", "clone": "clone"}[mode]
    if (
        connection.vendor != "postgresql"
        or not re.fullmatch(r"crypt15_[a-z0-9_]{1,48}", database["NAME"])
        or not re.fullmatch(r"crypt15-[a-z0-9-]+", database["HOST"])
    ):
        raise ValueError("Подключение к БД вне стенда CRYPT-15 запрещено.")
    token = required("CRYPT15_OWNER_TOKEN")
    if not re.fullmatch(r"[a-f0-9]{64}", token):
        raise ValueError("Недопустимый формат маркера владения.")
    expected = hashlib.sha256(token.encode("ascii")).hexdigest()
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT current_database(), current_user, current_schema(), "
            "database_name, owner_sha256, mode "
            "FROM crypt15_guard.ownership WHERE singleton"
        )
        rows = cursor.fetchall()
    if len(rows) == 1:
        name, role, schema, marked_database, digest, actual_mode = rows[0]
        if (
            name == database["NAME"]
            and name == marked_database
            and role == database["USER"]
            and schema == "public"
            and actual_mode == expected_mode
            and compare_digest(str(digest), expected)
        ):
            return
    raise ValueError("Маркер владения БД CRYPT-15 отсутствует или не совпадает.")
