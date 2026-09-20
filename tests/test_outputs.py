import csv
import io
import json
from datetime import datetime

import pytest
from rich.console import Console

from collection import CryptoCollection
from outputs import ConsoleOutput, CsvOutput, JsonOutput, ReportOutput


@pytest.fixture
def output_collection(asset_factory):
    return CryptoCollection(
        [
            asset_factory(name="Биткоин", symbol="BTC"),
            asset_factory(
                name="Ethereum",
                symbol="ETH",
                change_24h=-2.0,
                total_volume=3_000,
                market_cap=8_000,
            ),
            asset_factory(
                name="Solana",
                symbol="SOL",
                change_24h=1.25,
                total_volume=2_000,
                market_cap=6_000,
            ),
            asset_factory(
                name="Dogecoin",
                symbol="DOGE",
                change_24h=-7.5,
                total_volume=500,
                market_cap=1_000,
            ),
        ]
    )


def test_report_output_cannot_be_instantiated():
    with pytest.raises(TypeError):
        ReportOutput()


@pytest.mark.parametrize(
    "output_factory",
    [
        lambda tmp_path: ConsoleOutput(
            Console(file=io.StringIO(), force_terminal=False)
        ),
        lambda tmp_path: JsonOutput(tmp_path / "report.json"),
        lambda tmp_path: CsvOutput(tmp_path / "report.csv"),
    ],
    ids=["console", "json", "csv"],
)
def test_outputs_implement_report_output_interface(output_factory, tmp_path):
    output = output_factory(tmp_path)

    assert isinstance(output, ReportOutput)
    assert callable(output.generate)


def test_console_output_contains_report_data(output_collection):
    buffer = io.StringIO()
    console = Console(
        file=buffer,
        force_terminal=False,
        color_system=None,
        width=120,
    )
    output = ConsoleOutput(console)

    output.generate(output_collection, top=1)

    text = buffer.getvalue()
    assert "Топ-1 лидеров роста" in text
    assert "Топ-1 лидеров падения" in text
    assert "Биткоин" in text
    assert "Dogecoin" in text
    assert "Solana" not in text
    assert "Максимальный объём торгов" in text
    assert "Ethereum" in text
    assert "3000" in text
    assert "Суммарная капитализация" in text
    assert "25000" in text


def test_json_output_writes_complete_report(output_collection, tmp_path):
    report_path = tmp_path / "report.json"
    output = JsonOutput(report_path)

    output.generate(output_collection, top=2)

    assert report_path.is_file()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    datetime.strptime(report["generated_at"], "%Y-%m-%d %H:%M:%S")
    assert report["total_coins_analyzed"] == 4
    assert report["total_market_cap_usd"] == 25_000
    assert report["top_gainers"] == [
        {"name": "Биткоин", "symbol": "BTC", "change_24h": 5.5},
        {"name": "Solana", "symbol": "SOL", "change_24h": 1.25},
    ]
    assert report["top_losers"] == [
        {"name": "Dogecoin", "symbol": "DOGE", "change_24h": -7.5},
        {"name": "Ethereum", "symbol": "ETH", "change_24h": -2.0},
    ]
    assert report["highest_volume"] == {
        "name": "Ethereum",
        "symbol": "ETH",
        "volume_usd": 3_000,
    }
    assert isinstance(report["total_market_cap_usd"], int)
    assert isinstance(report["top_gainers"][0]["change_24h"], float)


def test_csv_output_writes_ordered_rows(output_collection, tmp_path):
    report_path = tmp_path / "report.csv"
    output = CsvOutput(report_path)

    output.generate(output_collection, top=2)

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
