import os

import requests
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, transaction

from crypto.models import CoinPrice, Snapshot
from providers import CoinGeckoProvider, CoinMarketCapProvider
from service import CryptoAnalysisService, NoDataForAnalysisError


class Command(BaseCommand):
    help = "Fetch market data and save a snapshot in PostgreSQL."

    def add_arguments(self, parser):
        parser.add_argument(
            "--source",
            choices=("coingecko", "cmc"),
            default="coingecko",
            help="Market data source (default: coingecko).",
        )

    def handle(self, *args, **options):
        source = options["source"]
        if source == "cmc":
            api_key = os.environ.get("COINMARKETCAP_API_KEY")
            if not api_key:
                raise CommandError("COINMARKETCAP_API_KEY не найден в .env")
            provider = CoinMarketCapProvider(api_key)
        elif source == "coingecko":
            provider = CoinGeckoProvider()
        else:
            raise CommandError("source должен быть coingecko или cmc")

        try:
            result = CryptoAnalysisService(provider).run(top=3)
        except NoDataForAnalysisError as exc:
            raise CommandError(str(exc)) from exc
        except requests.exceptions.RequestException as exc:
            raise CommandError("Не удалось получить данные из источника") from exc

        coins = result["coins"]
        try:
            with transaction.atomic():
                snapshot = Snapshot.objects.create()
                CoinPrice.objects.bulk_create(
                    [
                        CoinPrice(
                            snapshot=snapshot,
                            name=coin["name"],
                            symbol=coin["symbol"],
                            price=coin["price"],
                            change_24h=coin["change_24h"],
                            total_volume=coin["total_volume"],
                            market_cap=coin["market_cap"],
                        )
                        for coin in coins
                    ]
                )
        except DatabaseError as exc:
            raise CommandError("Не удалось сохранить снимок рынка") from exc

        self.stdout.write(
            self.style.SUCCESS(f"Snapshot {snapshot.pk}: сохранено монет {len(coins)}")
        )
