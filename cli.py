import logging
import os

import requests
import typer
from dotenv import load_dotenv
from rich.console import Console

from outputs import ConsoleOutput, CsvOutput, JsonOutput
from providers import CoinGeckoProvider, CoinMarketCapProvider
from service import CryptoAnalysisService

app = typer.Typer()

load_dotenv()

logging.basicConfig(
    filename="app.log",
    level=logging.ERROR,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)


def create_coingecko_provider():
    return CoinGeckoProvider()


def create_coinmarketcap_provider():
    api_key = os.getenv("COINMARKETCAP_API_KEY")

    if not api_key:
        raise typer.BadParameter("COINMARKETCAP_API_KEY не найден в .env")

    return CoinMarketCapProvider(api_key)


PROVIDERS = {
    "coingecko": create_coingecko_provider,
    "coinmarketcap": create_coinmarketcap_provider,
}


def create_console_output(console: Console):
    return ConsoleOutput(console)


def create_json_output():
    return JsonOutput("crypto_report.json")


def create_csv_output():
    return CsvOutput("crypto_report.csv")


OUTPUTS = {
    "console": create_console_output,
    "json": create_json_output,
    "csv": create_csv_output,
}


@app.command()
def run(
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
):
    if source not in PROVIDERS:
        raise typer.BadParameter("source должен быть coingecko или coinmarketcap")

    if output not in OUTPUTS:
        raise typer.BadParameter("output должен быть console, json или csv")

    provider = PROVIDERS[source]()
    console = Console()
    formatter = (
        create_console_output(console) if output == "console" else OUTPUTS[output]()
    )

    service = CryptoAnalysisService(
        provider=provider,
        output=formatter,
    )

    try:
        with console.status("[bold green]Получение данных...", spinner="dots"):
            service.run(top)
    except requests.exceptions.RequestException:
        logger.exception("Не удалось получить данные из источника %s", source)
        console.print("[red]Не удалось получить данные. Попробуйте позже.[/red]")
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
