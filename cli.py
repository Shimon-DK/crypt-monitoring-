import os

import typer
from dotenv import load_dotenv
from outputs import ConsoleOutput, CsvOutput, JsonOutput
from providers import CoinGeckoProvider, CoinMarketCapProvider
from rich.console import Console
from service import CryptoAnalysisService

app = typer.Typer()

load_dotenv()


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


def create_console_output():
    return ConsoleOutput(Console())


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
        help="Количество лидеров роста и падения",
    ),
):
    if source not in PROVIDERS:
        raise typer.BadParameter("source должен быть coingecko или coinmarketcap")

    if output not in OUTPUTS:
        raise typer.BadParameter("output должен быть console, json или csv")

    provider = PROVIDERS[source]()
    formatter = OUTPUTS[output]()

    service = CryptoAnalysisService(
        provider=provider,
        output=formatter,
    )

    service.run(top)


if __name__ == "__main__":
    app()
