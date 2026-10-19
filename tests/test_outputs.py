import csv
import io
from typing import Any, cast
from unittest.mock import Mock

import pytest
from rich.console import Console

from outputs import ConsoleOutput, CsvOutput, JsonOutput, ReportOutput
from service import AnalysisResult
from storage import JsonStorage


def test_report_output_cannot_be_instantiated():
    with pytest.raises(TypeError):
        cast(Any, ReportOutput)()


@pytest.mark.parametrize(
    "output_factory",
    [
        lambda tmp_path: ConsoleOutput(
            Console(file=io.StringIO(), force_terminal=False)
        ),
        lambda tmp_path: JsonOutput(JsonStorage(tmp_path / "report.json")),
        lambda tmp_path: CsvOutput(tmp_path / "report.csv"),
    ],
    ids=["console", "json", "csv"],
)
def test_outputs_implement_report_output_interface(output_factory, tmp_path):
    output = output_factory(tmp_path)

    assert isinstance(output, ReportOutput)
    assert callable(output.generate)


def test_console_output_contains_report_data(report_results: AnalysisResult) -> None:
    buffer = io.StringIO()
    console = Console(
        file=buffer,
        force_terminal=False,
        color_system=None,
        width=120,
    )
    output = ConsoleOutput(console)

    console_results: AnalysisResult = {
        **report_results,
        "top_gainers": report_results["top_gainers"][:1],
        "top_losers": report_results["top_losers"][:1],
    }

    output.generate(console_results, top=1)

    text = buffer.getvalue()
    assert "Топ-1 лидеров роста" in text
    assert "Топ-1 лидеров падения" in text
    gainers_section = text.split("Топ-1 лидеров роста", 1)[1].split(
        "Топ-1 лидеров падения", 1
    )[0]
    losers_section = text.split("Топ-1 лидеров падения", 1)[1].split(
        "Максимальный объём торгов", 1
    )[0]
    assert "Биткоин" in gainers_section
    assert "Биткоин" not in losers_section
    assert "Dogecoin" in losers_section
    assert "Dogecoin" not in gainers_section
    assert "Solana" not in text
    assert "Максимальный объём торгов" in text
    assert "Ethereum" in text
    assert "3000" in text
    assert "Суммарная капитализация" in text
    assert "25000" in text


def test_json_output_delegates_to_json_storage(report_results):
    storage = Mock(spec=JsonStorage)
    output = JsonOutput(storage)

    output.generate(report_results, top=2)

    storage.save.assert_called_once_with(report_results)


def test_csv_output_writes_ordered_rows(report_results, tmp_path):
    report_path = tmp_path / "report.csv"
    output = CsvOutput(report_path)

    output.generate(report_results, top=2)

    assert report_path.is_file()
    with report_path.open(encoding="utf-8", newline="") as report_file:
        rows = list(csv.reader(report_file))

    assert rows == [
        ["category", "name", "symbol", "change_24h"],
        ["gainer", "Биткоин", "BTC", "5.5"],
        ["gainer", "Solana", "SOL", "1.25"],
        ["loser", "Dogecoin", "DOGE", "-7.5"],
        ["loser", "Ethereum", "ETH", "-2.0"],
    ]
