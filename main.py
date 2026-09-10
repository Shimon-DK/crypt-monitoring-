import json
import logging
import time
from datetime import datetime

import requests
from rich.console import Console
from rich.table import Table

logging.basicConfig(
    filename="app.log",
    level=logging.ERROR,
)

console = Console()

URL = (
    "https://api.coingecko.com/api/v3/coins/markets"
    "?vs_currency=usd"
    "&order=market_cap_desc"
    "&per_page=50"
    "&page=1"
)


def retry(max_attempts, delay):
    def decorator(func):
        def wrapper(*args, **kwargs):
            for attempt in range(max_attempts):
                try:
                    return func(*args, **kwargs)

                except requests.exceptions.RequestException:
                    print(f"Ошибка сети. Попытка {attempt + 1} из {max_attempts}")

                    if attempt == max_attempts - 1:
                        raise

                    time.sleep(delay)

        return wrapper

    return decorator


@retry(max_attempts=3, delay=2)
def load_coins():
    response = requests.get(URL, timeout=10)
    response.raise_for_status()

    return response.json()


def analyze_coins(coins):
    sorted_coins = sorted(
        coins,
        key=lambda coin: coin["price_change_percentage_24h"],
        reverse=True,
    )

    top_three = sorted_coins[:3]
    top_three_losers = sorted_coins[-3:][::-1]

    highest_volume_coin = max(
        coins,
        key=lambda coin: coin["total_volume"],
    )

    total_market_cap = sum(coin["market_cap"] for coin in coins)

    return (
        top_three,
        top_three_losers,
        highest_volume_coin,
        total_market_cap,
    )


def print_top_table(title, coins_list, style):
    table = Table(title=title)

    table.add_column("Монета")
    table.add_column("Изменение за 24ч")

    for coin in coins_list:
        table.add_row(
            coin["name"],
            str(coin["price_change_percentage_24h"]),
            style=style,
        )

    console.print(table)


def print_summary_table(highest_volume_coin, total_market_cap):
    table = Table(title="Сводные показатели")

    table.add_column("Показатель")
    table.add_column("Значение")

    table.add_row(
        "Максимальный объём торгов",
        f'{highest_volume_coin["name"]} — {highest_volume_coin["total_volume"]}',
    )

    table.add_row(
        "Суммарная капитализация",
        str(total_market_cap),
    )

    console.print(table)


try:
    with console.status("Загрузка данных..."):
        coins = load_coins()

except requests.exceptions.RequestException:
    logging.exception("Ошибка при загрузке данных из CoinGecko")
    console.print("Не удалось загрузить данные. Попробуйте позже.")
    raise SystemExit


(
    top_three,
    top_three_losers,
    highest_volume_coin,
    total_market_cap,
) = analyze_coins(coins)


report = {
    "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    "total_coins_analyzed": len(coins),
    "total_market_cap_usd": total_market_cap,
    "top_gainers": [
        {
            "name": coin["name"],
            "symbol": coin["symbol"],
            "change_24h": coin["price_change_percentage_24h"],
        }
        for coin in top_three
    ],
    "top_losers": [
        {
            "name": coin["name"],
            "symbol": coin["symbol"],
            "change_24h": coin["price_change_percentage_24h"],
        }
        for coin in top_three_losers
    ],
    "highest_volume": {
        "name": highest_volume_coin["name"],
        "symbol": highest_volume_coin["symbol"],
        "volume_usd": highest_volume_coin["total_volume"],
    },
}
with open("crypto_report.json", "w", encoding="utf-8") as file:
    json.dump(
        report,
        file,
        indent=4,
        ensure_ascii=False,
    )

print_top_table(
    "Топ-3 лидера роста:",
    top_three,
    "green",
)

console.print()

print_top_table(
    "Топ-3 лидера падения:",
    top_three_losers,
    "red",
)

console.print()

print_summary_table(
    highest_volume_coin,
    total_market_cap,
)
