import json
import sqlite3
from abc import ABC, abstractmethod


class BaseStorage(ABC):
    @abstractmethod
    def save(self, results: dict) -> None:
        pass


class JsonStorage(BaseStorage):
    def __init__(self, file_path: str):
        self.file_path = file_path

    def save(self, results: dict) -> None:
        with open(
            self.file_path,
            "w",
            encoding="utf-8",
        ) as file:
            json.dump(
                results,
                file,
                indent=4,
                ensure_ascii=False,
            )


class SqliteStorage(BaseStorage):
    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        if self.connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise RuntimeError("SQLite foreign keys не удалось включить")
        with self.connection:
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS snapshots (
                    id INTEGER PRIMARY KEY,
                    created_at TEXT NOT NULL
                )
                """
            )
            self.connection.execute(
                """
                CREATE TABLE IF NOT EXISTS coin_prices (
                    id INTEGER PRIMARY KEY,
                    snapshot_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    price REAL NOT NULL,
                    change_24h REAL NOT NULL,
                    total_volume REAL NOT NULL,
                    market_cap REAL NOT NULL,
                    FOREIGN KEY (snapshot_id) REFERENCES snapshots(id)
                )
                """
            )
            self.connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS coin_prices_snapshot_symbol_unique
                ON coin_prices (snapshot_id, symbol COLLATE NOCASE)
                """
            )

    def close(self) -> None:
        self.connection.close()

    def save(self, results: dict) -> None:
        with self.connection:
            cursor = self.connection.execute(
                "INSERT INTO snapshots (created_at) VALUES (?)",
                (results["generated_at"],),
            )
            self.connection.executemany(
                """
                INSERT INTO coin_prices (
                    snapshot_id, name, symbol, price,
                    change_24h, total_volume, market_cap
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    (
                        cursor.lastrowid,
                        coin["name"],
                        coin["symbol"],
                        coin["price"],
                        coin["change_24h"],
                        coin["total_volume"],
                        coin["market_cap"],
                    )
                    for coin in results["coins"]
                ),
            )

    def _fetch_all(self, query: str, parameters: tuple = ()) -> list[dict]:
        cursor = self.connection.execute(query, parameters)
        return [dict(row) for row in cursor.fetchall()]

    def list_snapshots(self) -> list[dict]:
        return self._fetch_all(
            "SELECT id, created_at FROM snapshots ORDER BY id"
        )

    def price_history(self, symbol: str) -> list[dict]:
        return self._fetch_all(
            """
            SELECT snapshots.id AS snapshot_id, snapshots.created_at,
                   coin_prices.symbol, coin_prices.price
            FROM snapshots
            JOIN coin_prices ON coin_prices.snapshot_id = snapshots.id
            WHERE coin_prices.symbol = ? COLLATE NOCASE
            ORDER BY snapshots.created_at, snapshots.id
            """,
            (symbol,),
        )

    def compare_snapshots(self, first_id: int, second_id: int) -> list[dict]:
        return self._fetch_all(
            """
            WITH first AS (
                SELECT * FROM coin_prices WHERE snapshot_id = ?
            ), second AS (
                SELECT * FROM coin_prices WHERE snapshot_id = ?
            )
            SELECT first.name AS name, first.symbol AS symbol,
                   first.price AS first_price,
                   second.price AS second_price,
                   second.price - first.price AS price_change
            FROM first
            LEFT JOIN second
              ON first.symbol = second.symbol COLLATE NOCASE
            UNION ALL
            SELECT second.name, second.symbol,
                   NULL AS first_price,
                   second.price AS second_price,
                   NULL AS price_change
            FROM second
            LEFT JOIN first ON first.symbol = second.symbol COLLATE NOCASE
            WHERE first.id IS NULL
            ORDER BY symbol
            """,
            (first_id, second_id),
        )

    def _top_changes(self, limit: int, direction: str) -> list[dict]:
        directions = {"gainers": "DESC", "losers": "ASC"}
        order = directions[direction]
        return self._fetch_all(
            f"""
            SELECT name, symbol, change_24h
            FROM coin_prices
            WHERE snapshot_id = (SELECT MAX(id) FROM snapshots)
            ORDER BY change_24h {order}, symbol
            LIMIT ?
            """,
            (limit,),
        )

    def top_gainers(self, limit: int = 5) -> list[dict]:
        return self._top_changes(limit, "gainers")

    def top_losers(self, limit: int = 5) -> list[dict]:
        return self._top_changes(limit, "losers")
