import sqlite3
from typing import cast
from unittest.mock import Mock, patch

import pytest

import main
from settings import StorageType, settings
from storage import JsonStorage, SqliteStorage
from storage_factory import create_storage


def test_create_storage_returns_json_storage():
    storage = create_storage(StorageType.JSON)

    assert isinstance(storage, JsonStorage)
    assert storage.file_path == "crypto_snapshots.json"


def test_create_storage_returns_persistent_sqlite_storage(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    storage = create_storage(StorageType.SQLITE)
    try:
        assert isinstance(storage, SqliteStorage)
        assert (tmp_path / "crypto_snapshots.db").is_file()
    finally:
        cast(SqliteStorage, storage).close()


def test_factory_closes_connection_on_duplicate_index_failure():
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE coin_prices "
        "(id INTEGER PRIMARY KEY, snapshot_id INTEGER, symbol TEXT)"
    )
    connection.executemany(
        "INSERT INTO coin_prices (snapshot_id, symbol) VALUES (?, ?)",
        [(1, "BTC"), (1, "btc")],
    )
    connection.commit()

    with (
        patch("storage_factory.sqlite3.connect", return_value=connection),
        pytest.raises(sqlite3.IntegrityError),
    ):
        create_storage(StorageType.SQLITE)

    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connection.execute("SELECT 1")


def test_main_uses_configured_storage_factory():
    storage = JsonStorage("crypto_snapshots.json")
    app = Mock(name="app")

    with (
        patch("main.create_storage", return_value=storage) as factory,
        patch("main.create_app", return_value=app) as app_factory,
    ):
        main.main()

    factory.assert_called_once_with(settings.storage)
    app_factory.assert_called_once_with(storage)
    app.assert_called_once_with()


@pytest.mark.parametrize("fails", [False, True])
def test_main_closes_sqlite_connection_after_cli(fails):
    connection = sqlite3.connect(":memory:")
    storage = SqliteStorage(connection)
    app = Mock(name="app")
    if fails:
        app.side_effect = RuntimeError("CLI failed")

    with (
        patch("main.create_storage", return_value=storage),
        patch("main.create_app", return_value=app),
    ):
        if fails:
            with pytest.raises(RuntimeError, match="CLI failed"):
                main.main()
        else:
            main.main()

    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connection.execute("SELECT 1")
