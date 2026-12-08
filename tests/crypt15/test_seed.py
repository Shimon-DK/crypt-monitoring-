from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from crypto.management.commands.seed_crypt15 import (
    SNAPSHOTS,
    SYMBOLS,
    price_fields,
    require_empty,
    snapshot_time,
)
from tools.crypt15.artifacts import decode_param, encode_param
from tools.crypt15.guard import require_owned


def test_seed_shape_and_reproducibility():
    assert SNAPSHOTS == 500
    assert len(SYMBOLS) == len({symbol.lower() for symbol in SYMBOLS}) == 100
    assert {"BTC", "ETH"} <= set(SYMBOLS)
    assert snapshot_time(0) == snapshot_time(1)
    assert snapshot_time(499).tzinfo is UTC
    assert snapshot_time(499) > snapshot_time(0)
    all_prices = [
        price_fields(i, j) for i in range(SNAPSHOTS) for j in range(len(SYMBOLS))
    ]
    assert len(all_prices) == 50_000
    assert all(price["price"] > 0 and price["market_cap"] > 0 for price in all_prices)
    assert len({price["price"] for price in all_prices}) > 100
    assert all_prices[-1] == price_fields(499, 99)


def test_guard_rejects_non_isolated_endpoint_before_connecting():
    connection = MagicMock(
        vendor="postgresql", settings_dict={"NAME": "crypt15_seed", "HOST": "other-db"}
    )
    with pytest.raises(ValueError, match="вне стенда"):
        require_owned(connection, "source")
    connection.cursor.assert_not_called()


def test_guard_rejects_cloned_source_marker(monkeypatch):
    monkeypatch.setenv("CRYPT15_OWNER_TOKEN", "a" * 64)
    connection = MagicMock(
        vendor="postgresql",
        settings_dict={
            "NAME": "crypt15_clone",
            "HOST": "crypt15-db",
            "USER": "benchmark",
        },
    )
    cursor = connection.cursor.return_value.__enter__.return_value
    digest = sha256(b"a" * 64).hexdigest()
    cursor.fetchall.return_value = [
        ("crypt15_clone", "benchmark", "public", "crypt15_seed", digest, "source")
    ]
    with pytest.raises(ValueError, match="маркер|Маркер"):
        require_owned(connection, "clone")
    cursor.fetchall.return_value = [
        ("crypt15_clone", "benchmark", "public", "crypt15_clone", digest, "clone")
    ]
    require_owned(connection, "clone")


def test_repeat_seed_rejected_when_snapshot_table_is_nonempty():
    cursor = MagicMock()
    cursor.fetchall.return_value = [("crypto_snapshot",), ("django_migrations",)]
    cursor.fetchone.return_value = (True,)
    connection = SimpleNamespace(
        cursor=MagicMock(), ops=SimpleNamespace(quote_name=lambda name: f'"{name}"')
    )
    connection.cursor.return_value.__enter__.return_value = cursor
    with pytest.raises(ValueError, match="пустой"):
        require_empty(connection)
    cursor.execute.assert_called_with(
        'SELECT EXISTS (SELECT 1 FROM public."crypto_snapshot")'
    )


def test_capture_round_trips_bound_values():
    values = [5, "BTC", Decimal("0.2500"), datetime(2020, 1, 1, tzinfo=UTC), None]
    assert decode_param(encode_param(values)) == values
