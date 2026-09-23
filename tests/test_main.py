import importlib
import sys
from unittest.mock import Mock, patch

import pytest

from settings import StorageType, settings
from storage import BaseStorage, JsonStorage
from storage_factory import create_storage


def test_create_storage_returns_json_storage():
    storage = create_storage(StorageType.JSON)

    assert isinstance(storage, JsonStorage)
    assert storage.file_path == "crypto_snapshots.json"


def test_create_storage_rejects_sqlite_until_implementation_exists():
    with pytest.raises(NotImplementedError, match="SQLite storage"):
        create_storage(StorageType.SQLITE)


def test_main_uses_configured_storage_factory():
    storage = Mock(spec=BaseStorage)
    app = Mock(name="app")
    sys.modules.pop("main", None)

    with (
        patch("storage_factory.create_storage", return_value=storage) as factory,
        patch("cli.create_app", return_value=app) as app_factory,
    ):
        main = importlib.import_module("main")

    factory.assert_called_once_with(settings.storage)
    app_factory.assert_called_once_with(storage)
    assert main.storage is storage
    assert main.app is app
