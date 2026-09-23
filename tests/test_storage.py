import json
from copy import deepcopy

import pytest

from storage import BaseStorage, JsonStorage


def test_base_storage_cannot_be_instantiated():
    with pytest.raises(TypeError):
        BaseStorage()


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
