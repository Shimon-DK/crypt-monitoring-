import pytest

from settings import Settings, StorageType


def test_settings_uses_json_storage_by_default(monkeypatch):
    monkeypatch.delenv("STORAGE", raising=False)

    settings = Settings()

    assert settings.storage is StorageType.JSON


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("json", StorageType.JSON),
        ("sqlite", StorageType.SQLITE),
    ],
)
def test_settings_reads_storage_from_environment(monkeypatch, value, expected):
    monkeypatch.setenv("STORAGE", value)

    settings = Settings()

    assert settings.storage is expected


def test_settings_rejects_invalid_storage(monkeypatch):
    monkeypatch.setenv("STORAGE", "unknown")

    with pytest.raises(ValueError, match="unknown"):
        _ = Settings().storage


def test_settings_reads_both_environment_values_after_import(monkeypatch):
    settings = Settings()
    monkeypatch.setenv("STORAGE", "json")
    monkeypatch.setenv("COINMARKETCAP_API_KEY", "first")
    assert settings.storage is StorageType.JSON
    assert settings.coinmarketcap_api_key == "first"

    monkeypatch.setenv("STORAGE", "sqlite")
    monkeypatch.setenv("COINMARKETCAP_API_KEY", "second")
    assert settings.storage is StorageType.SQLITE
    assert settings.coinmarketcap_api_key == "second"
