import sqlite3

from settings import StorageType
from storage import BaseStorage, JsonStorage, SqliteStorage


def create_storage(storage_type: StorageType) -> BaseStorage:
    if storage_type is StorageType.JSON:
        return JsonStorage("crypto_snapshots.json")

    if storage_type is StorageType.SQLITE:
        return SqliteStorage(sqlite3.connect("crypto_snapshots.db"))

    raise ValueError(f"Неподдерживаемый тип storage: {storage_type}")
