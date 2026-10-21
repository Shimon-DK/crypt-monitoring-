import json
import sqlite3
from copy import deepcopy
from typing import Any, cast

import pytest

from storage import BaseStorage, JsonStorage, SqliteStorage


@pytest.fixture
def sqlite_storage(sqlite_connection):
    return SqliteStorage(sqlite_connection)


@pytest.fixture
def two_snapshots(sqlite_storage, report_results):
    sqlite_storage.save(report_results)
    later_results = deepcopy(report_results)
    later_results["generated_at"] = "2026-09-21 13:00:00"
    later_results["coins"][0]["symbol"] = "btc"
    later_results["coins"][0]["price"] = 125.0
    later_results["coins"][1]["price"] = 70.0
    sqlite_storage.save(later_results)
    return sqlite_storage


def test_base_storage_cannot_be_instantiated():
    with pytest.raises(TypeError):
        cast(Any, BaseStorage)()


def test_json_storage_implements_base_storage(tmp_path):
    storage = JsonStorage(tmp_path / "report.json")

    assert isinstance(storage, BaseStorage)


def test_json_storage_saves_complete_results_without_mutating_input(
    report_results,
    tmp_path,
):
    report_path = tmp_path / "nested" / "report.json"
    report_path.parent.mkdir()
    storage = JsonStorage(report_path)
    original_results = deepcopy(report_results)

    storage.save(report_results)

    assert storage.file_path == report_path
    assert report_path.is_file()
    report_text = report_path.read_text(encoding="utf-8")
    saved_results = json.loads(report_text)
    assert saved_results == report_results
    assert saved_results["coins"] == report_results["coins"]
    assert saved_results["total_coins_analyzed"] == 4
    assert saved_results["total_market_cap_usd"] == 25_000
    assert saved_results["top_gainers"] == report_results["top_gainers"]
    assert saved_results["top_losers"] == report_results["top_losers"]
    assert saved_results["highest_volume"] == report_results["highest_volume"]
    assert "Биткоин" in report_text
    assert report_results == original_results


def test_sqlite_storage_creates_schema_and_enforces_foreign_key(
    sqlite_storage, sqlite_connection
):
    assert isinstance(sqlite_storage, BaseStorage)
    tables = {
        row[0]
        for row in sqlite_connection.execute(
            "SELECT name FROM sqlite_master WHERE type = ?", ("table",)
        )
    }
    assert {"snapshots", "coin_prices"} <= tables
    assert sqlite_connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert sqlite_connection.row_factory is sqlite3.Row
    foreign_keys = sqlite_connection.execute(
        "PRAGMA foreign_key_list(coin_prices)"
    ).fetchall()
    assert any(
        row[2] == "snapshots" and row[3] == "snapshot_id" for row in foreign_keys
    )

    with pytest.raises(sqlite3.IntegrityError), sqlite_connection:
        sqlite_connection.execute(
            """
            INSERT INTO coin_prices (
                snapshot_id, name, symbol, price,
                change_24h, total_volume, market_cap
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (999, "Orphan", "ORPHAN", 1, 1, 1, 1),
        )


def test_sqlite_save_stores_all_coins_and_appends_snapshots(
    sqlite_storage, sqlite_connection, report_results
):
    original = deepcopy(report_results)
    sqlite_storage.save(report_results)

    snapshots = sqlite_storage.list_snapshots()
    assert len(snapshots) == 1
    assert snapshots[0]["created_at"] == report_results["generated_at"]
    first_id = snapshots[0]["id"]
    rows = [
        tuple(row)
        for row in sqlite_connection.execute(
            """
            SELECT snapshot_id, name, symbol, price, change_24h,
                   total_volume, market_cap
            FROM coin_prices WHERE snapshot_id = ? ORDER BY symbol
            """,
            (first_id,),
        ).fetchall()
    ]
    assert rows == sorted(
        (
            (
                first_id,
                coin["name"],
                coin["symbol"],
                coin["price"],
                coin["change_24h"],
                coin["total_volume"],
                coin["market_cap"],
            )
            for coin in report_results["coins"]
        ),
        key=lambda row: row[2],
    )
    assert report_results == original

    sqlite_storage.save(report_results)

    snapshots = sqlite_storage.list_snapshots()
    assert len(snapshots) == 2
    assert snapshots[0]["id"] == first_id
    assert snapshots[1]["id"] != first_id
    assert sqlite_connection.execute(
        "SELECT COUNT(*) FROM coin_prices WHERE snapshot_id = ?", (first_id,)
    ).fetchone()[0] == len(report_results["coins"])
    assert sqlite_connection.execute(
        "SELECT COUNT(*) FROM coin_prices WHERE snapshot_id = ?",
        (snapshots[1]["id"],),
    ).fetchone()[0] == len(report_results["coins"])


def test_sqlite_save_rolls_back_snapshot_if_coin_insert_fails(
    sqlite_storage, report_results
):
    invalid_results = deepcopy(report_results)
    del invalid_results["coins"][1]["price"]

    with pytest.raises(KeyError, match="price"):
        sqlite_storage.save(invalid_results)

    assert sqlite_storage.list_snapshots() == []
    assert (
        sqlite_storage.connection.execute(
            "SELECT COUNT(*) FROM coin_prices"
        ).fetchone()[0]
        == 0
    )


@pytest.mark.parametrize("duplicate_symbol", ["BTC", "btc"])
def test_sqlite_save_rejects_duplicate_symbols_atomically(
    sqlite_storage, report_results, duplicate_symbol
):
    results = deepcopy(report_results)
    results["coins"].append(
        {**results["coins"][0], "name": "Другой Биткоин", "symbol": duplicate_symbol}
    )

    with pytest.raises(sqlite3.IntegrityError):
        sqlite_storage.save(results)

    assert sqlite_storage.list_snapshots() == []
    assert (
        sqlite_storage.connection.execute(
            "SELECT COUNT(*) FROM coin_prices"
        ).fetchone()[0]
        == 0
    )


def test_sqlite_schema_rejects_case_insensitive_duplicate_from_direct_sql(
    sqlite_storage, report_results
):
    sqlite_storage.save(report_results)
    snapshot_id = sqlite_storage.list_snapshots()[0]["id"]

    with pytest.raises(sqlite3.IntegrityError):
        sqlite_storage.connection.execute(
            """
            INSERT INTO coin_prices (
                snapshot_id, name, symbol, price, change_24h, total_volume, market_cap
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (snapshot_id, "Another Bitcoin", "btc", 1, 0, 0, 0),
        )


def test_compare_snapshots_includes_coins_on_either_side(
    sqlite_storage, report_results
):
    first = deepcopy(report_results)
    first["coins"] = [first["coins"][0], first["coins"][1]]
    second = deepcopy(report_results)
    second["generated_at"] = "2026-09-21 13:00:00"
    second["coins"] = [
        {**second["coins"][0], "symbol": "btc", "price": 125.0},
        {**second["coins"][2], "price": 5.0},
    ]
    sqlite_storage.save(first)
    sqlite_storage.save(second)
    first_id, second_id = [row["id"] for row in sqlite_storage.list_snapshots()]

    assert sqlite_storage.compare_snapshots(first_id, second_id) == [
        {
            "name": "Биткоин",
            "symbol": "BTC",
            "first_price": 100.0,
            "second_price": 125.0,
            "price_change": 25.0,
        },
        {
            "name": "Ethereum",
            "symbol": "ETH",
            "first_price": 80.0,
            "second_price": None,
            "price_change": None,
        },
        {
            "name": "Solana",
            "symbol": "SOL",
            "first_price": None,
            "second_price": 5.0,
            "price_change": None,
        },
    ]


def test_compare_snapshots_with_empty_side_keeps_available_coins(
    sqlite_storage, report_results
):
    empty = {**report_results, "coins": []}
    single = {**report_results, "coins": [report_results["coins"][0]]}
    sqlite_storage.save(empty)
    sqlite_storage.save(single)
    empty_id, single_id = [row["id"] for row in sqlite_storage.list_snapshots()]

    assert sqlite_storage.compare_snapshots(empty_id, single_id) == [
        {
            "name": "Биткоин",
            "symbol": "BTC",
            "first_price": None,
            "second_price": 100.0,
            "price_change": None,
        }
    ]
    assert sqlite_storage.compare_snapshots(single_id, empty_id) == [
        {
            "name": "Биткоин",
            "symbol": "BTC",
            "first_price": 100.0,
            "second_price": None,
            "price_change": None,
        }
    ]


def test_top_changes_rejects_unlisted_sort_direction(sqlite_storage):
    with pytest.raises(KeyError):
        sqlite_storage._top_changes(5, "DESC; DROP TABLE snapshots")


def test_price_history_joins_snapshots_in_time_order(two_snapshots):
    first, second = two_snapshots.list_snapshots()

    assert two_snapshots.price_history("BTC") == [
        {
            "snapshot_id": first["id"],
            "created_at": first["created_at"],
            "symbol": "BTC",
            "price": 100.0,
        },
        {
            "snapshot_id": second["id"],
            "created_at": second["created_at"],
            "symbol": "btc",
            "price": 125.0,
        },
    ]
    assert two_snapshots.price_history("UNKNOWN") == []


def test_compare_snapshots_uses_matching_symbols_and_sql_price_difference(
    two_snapshots,
):
    first, second = two_snapshots.list_snapshots()

    comparison = two_snapshots.compare_snapshots(first["id"], second["id"])

    assert len(comparison) == 4
    assert {row["symbol"] for row in comparison} == {"BTC", "ETH", "SOL", "DOGE"}
    assert next(row for row in comparison if row["symbol"] == "BTC") == {
        "name": "Биткоин",
        "symbol": "BTC",
        "first_price": 100.0,
        "second_price": 125.0,
        "price_change": 25.0,
    }
    assert (
        next(row for row in comparison if row["symbol"] == "ETH")["price_change"]
        == -10.0
    )


def test_top_changes_use_latest_snapshot_and_default_limit(
    sqlite_storage, report_results
):
    first_results = deepcopy(report_results)
    first_results["coins"][0]["change_24h"] = 100
    sqlite_storage.save(first_results)

    latest_results = deepcopy(report_results)
    latest_results["generated_at"] = "2026-09-21 13:00:00"
    latest_results["coins"].extend(
        [
            {
                **report_results["coins"][0],
                "name": "Alpha",
                "symbol": "ALPHA",
                "change_24h": 11,
            },
            {
                **report_results["coins"][0],
                "name": "Omega",
                "symbol": "OMEGA",
                "change_24h": -9,
            },
        ]
    )
    sqlite_storage.save(latest_results)

    assert [row["symbol"] for row in sqlite_storage.top_gainers()] == [
        "ALPHA",
        "BTC",
        "SOL",
        "ETH",
        "DOGE",
    ]
    assert [row["symbol"] for row in sqlite_storage.top_losers()] == [
        "OMEGA",
        "DOGE",
        "ETH",
        "SOL",
        "BTC",
    ]
    assert [row["symbol"] for row in sqlite_storage.top_gainers(2)] == ["ALPHA", "BTC"]
