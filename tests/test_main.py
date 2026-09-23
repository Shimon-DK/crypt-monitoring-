import importlib
import sys

from storage import JsonStorage


def test_main_configures_storage_without_creating_snapshot_file(
    tmp_path,
    monkeypatch,
):
    monkeypatch.chdir(tmp_path)
    sys.modules.pop("main", None)

    main = importlib.import_module("main")

    assert isinstance(main.storage, JsonStorage)
    assert main.storage.file_path == "crypto_snapshots.json"
    assert not (tmp_path / "crypto_snapshots.json").exists()
