import csv
import json
from abc import ABC, abstractmethod
from datetime import datetime

from rich.console import Console
from rich.table import Table

from collection import CryptoCollection


class ReportOutput(ABC):
    @abstractmethod
    def generate(self, collection: CryptoCollection, top: int):
        pass


class ConsoleOutput(ReportOutput):
    def __init__(self, console: Console):
        self.console = console

    def _create_change_table(self, title, assets, style):
        table = Table(title=title)
        table.add_column("Монета")
        table.add_column("Изменение за 24ч")

        for asset in assets:
            table.add_row(
                asset.name,
                f"{asset.change_24h:.2f}%",
                style=style,
            )

        return table

    def generate(self, collection: CryptoCollection, top: int):
        gainers = collection.top_gainers(top)
        losers = collection.top_losers(top)
        highest_volume = collection.highest_volume()
        total_market_cap = collection.total_market_cap()

        gainers_table = self._create_change_table(
            f"Топ-{top} лидеров роста",
            gainers,
            "green",
        )
        losers_table = self._create_change_table(
            f"Топ-{top} лидеров падения",
            losers,
            "red",
        )

        summary_table = Table(title="Сводные показатели")
        summary_table.add_column("Показатель")
        summary_table.add_column("Значение")

        summary_table.add_row(
            "Максимальный объём торгов",
            f"{highest_volume.name} — {highest_volume.total_volume}",
        )

        summary_table.add_row(
            "Суммарная капитализация",
            str(total_market_cap),
        )

        self.console.print(gainers_table)
        self.console.print()
        self.console.print(losers_table)
        self.console.print()
        self.console.print(summary_table)


class JsonOutput(ReportOutput):
    def __init__(self, file_path: str):
        self.file_path = file_path

    def generate(self, collection: CryptoCollection, top: int):
        gainers = collection.top_gainers(top)
        losers = collection.top_losers(top)
        highest_volume = collection.highest_volume()

        report = {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "total_coins_analyzed": len(collection.assets),
            "total_market_cap_usd": collection.total_market_cap(),
            "top_gainers": [
                {
                    "name": asset.name,
                    "symbol": asset.symbol,
                    "change_24h": asset.change_24h,
                }
                for asset in gainers
            ],
            "top_losers": [
                {
                    "name": asset.name,
                    "symbol": asset.symbol,
                    "change_24h": asset.change_24h,
                }
                for asset in losers
            ],
            "highest_volume": {
                "name": highest_volume.name,
                "symbol": highest_volume.symbol,
                "volume_usd": highest_volume.total_volume,
            },
        }

        with open(
            self.file_path,
            "w",
            encoding="utf-8",
        ) as file:
            json.dump(
                report,
                file,
                indent=4,
                ensure_ascii=False,
            )


class CsvOutput(ReportOutput):
    def __init__(self, file_path: str):
        self.file_path = file_path

    def generate(self, collection: CryptoCollection, top: int):
        gainers = collection.top_gainers(top)
        losers = collection.top_losers(top)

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

            for asset in gainers:
                writer.writerow(
                    [
                        "gainer",
                        asset.name,
                        asset.symbol,
                        asset.change_24h,
                    ]
                )

            for asset in losers:
                writer.writerow(
                    [
                        "loser",
                        asset.name,
                        asset.symbol,
                        asset.change_24h,
                    ]
                )
