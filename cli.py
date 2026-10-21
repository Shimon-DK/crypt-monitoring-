import logging
from collections.abc import Callable

import requests
import typer
from rich.console import Console

from outputs import ConsoleOutput, CsvOutput, JsonOutput, ReportOutput
from providers import CoinGeckoProvider, CoinMarketCapProvider, CryptoDataSource
from service import CryptoAnalysisService, NoDataForAnalysisError
from settings import settings
from storage import BaseStorage, JsonStorage, SqliteStorage

logging.basicConfig(
    filename="app.log",
    level=logging.ERROR,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)


def create_coingecko_provider() -> CoinGeckoProvider:
    return CoinGeckoProvider()


def create_coinmarketcap_provider() -> CoinMarketCapProvider:
    api_key = settings.coinmarketcap_api_key

    if not api_key:
        raise typer.BadParameter("COINMARKETCAP_API_KEY не найден в .env")

    return CoinMarketCapProvider(api_key)


PROVIDERS: dict[str, Callable[[], CryptoDataSource]] = {
    "coingecko": create_coingecko_provider,
    "coinmarketcap": create_coinmarketcap_provider,
}


def create_json_output() -> JsonOutput:
    return JsonOutput(JsonStorage("crypto_report.json"))


def create_csv_output() -> CsvOutput:
    return CsvOutput("crypto_report.csv")


def create_app(storage: BaseStorage) -> typer.Typer:
    app = typer.Typer()

    def sqlite_storage() -> SqliteStorage:
        if not isinstance(storage, SqliteStorage):
            typer.echo("Эта команда доступна только при STORAGE=sqlite")
            raise typer.Exit(code=1)
        return storage

    @app.callback(invoke_without_command=True)
    def run(
        ctx: typer.Context,
        source: str = typer.Option(
            "coingecko",
            "--source",
            help="Источник данных: coingecko или coinmarketcap",
        ),
        output: str = typer.Option(
            "console",
            "--output",
            help="Формат вывода: console, json или csv",
        ),
        top: int = typer.Option(
            3,
            "--top",
            min=1,
            help="Количество лидеров роста и падения",
        ),
    ) -> None:
        if ctx.invoked_subcommand is not None:
            return

        if source not in PROVIDERS:
            raise typer.BadParameter("source должен быть coingecko или coinmarketcap")

        console = Console()
        outputs: dict[str, Callable[[], ReportOutput]] = {
            "console": lambda: ConsoleOutput(console),
            "json": create_json_output,
            "csv": create_csv_output,
        }

        if output not in outputs:
            raise typer.BadParameter("output должен быть console, json или csv")

        provider = PROVIDERS[source]()
        formatter = outputs[output]()
        service = CryptoAnalysisService(provider=provider)

        try:
            with console.status("[bold green]Получение данных...", spinner="dots"):
                results = service.run(top)
                storage.save(results)
                formatter.generate(results, top)
        except NoDataForAnalysisError:
            logger.error("Источник %s не вернул данные для анализа", source)
            console.print("[yellow]Источник не вернул данные для анализа.[/yellow]")
            raise typer.Exit(code=1)
        except requests.exceptions.RequestException:
            logger.exception("Не удалось получить данные из источника %s", source)
            console.print("[red]Не удалось получить данные. Попробуйте позже.[/red]")
            raise typer.Exit(code=1)

    @app.command("list-snapshots")
    def list_snapshots() -> None:
        for snapshot in sqlite_storage().list_snapshots():
            typer.echo(f"{snapshot['id']}  {snapshot['created_at']}")

    @app.command("compare-snapshots")
    def compare_snapshots(first_id: int, second_id: int) -> None:
        for coin in sqlite_storage().compare_snapshots(first_id, second_id):
            first_price = (
                "нет данных"
                if coin["first_price"] is None
                else str(coin["first_price"])
            )
            second_price = (
                "нет данных"
                if coin["second_price"] is None
                else str(coin["second_price"])
            )
            change = (
                "нет данных"
                if coin["price_change"] is None
                else f"{coin['price_change']:+g}"
            )
            typer.echo(
                f"{coin['name']} ({coin['symbol']}): "
                f"{first_price} → {second_price} "
                f"({change})"
            )

    return app
