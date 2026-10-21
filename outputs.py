from __future__ import annotations

import csv
from abc import ABC, abstractmethod
from collections.abc import Sequence
from os import PathLike
from typing import TYPE_CHECKING

from rich.console import Console
from rich.table import Table

from storage import JsonStorage

if TYPE_CHECKING:
    from service import AnalysisResult, AssetChange


class ReportOutput(ABC):
    @abstractmethod
    def generate(self, results: AnalysisResult, top: int) -> None:
        pass


class ConsoleOutput(ReportOutput):
    def __init__(self, console: Console) -> None:
        self.console = console

    def _create_change_table(
        self, title: str, assets: Sequence[AssetChange], style: str
    ) -> Table:
        table = Table(title=title)
        table.add_column("Монета")
        table.add_column("Изменение за 24ч")

        for asset in assets:
            table.add_row(
                asset["name"],
                f"{asset['change_24h']:.2f}%",
                style=style,
            )

        return table

    def generate(self, results: AnalysisResult, top: int) -> None:
        gainers_table = self._create_change_table(
            f"Топ-{top} лидеров роста",
            results["top_gainers"],
            "green",
        )
        losers_table = self._create_change_table(
            f"Топ-{top} лидеров падения",
            results["top_losers"],
            "red",
        )

        summary_table = Table(title="Сводные показатели")
        summary_table.add_column("Показатель")
        summary_table.add_column("Значение")

        summary_table.add_row(
            "Максимальный объём торгов",
            (
                f"{results['highest_volume']['name']} — "
                f"{results['highest_volume']['volume_usd']}"
            ),
        )

        summary_table.add_row(
            "Суммарная капитализация",
            str(results["total_market_cap_usd"]),
        )

        self.console.print(gainers_table)
        self.console.print()
        self.console.print(losers_table)
        self.console.print()
        self.console.print(summary_table)


class JsonOutput(ReportOutput):
    def __init__(self, storage: JsonStorage) -> None:
        self.storage = storage

    def generate(self, results: AnalysisResult, top: int) -> None:
        self.storage.save(results)


class CsvOutput(ReportOutput):
    def __init__(self, file_path: str | PathLike[str]) -> None:
        self.file_path = file_path

    def generate(self, results: AnalysisResult, top: int) -> None:
        with open(
            self.file_path,
            "w",
            encoding="utf-8",
            newline="",
        ) as file:
            writer = csv.writer(file)

            writer.writerow(
                [
                    "category",
                    "name",
                    "symbol",
                    "change_24h",
                ]
            )

            for asset in results["top_gainers"]:
                writer.writerow(
                    [
                        "gainer",
                        asset["name"],
                        asset["symbol"],
                        asset["change_24h"],
                    ]
                )

            for asset in results["top_losers"]:
                writer.writerow(
                    [
                        "loser",
                        asset["name"],
                        asset["symbol"],
                        asset["change_24h"],
                    ]
                )
