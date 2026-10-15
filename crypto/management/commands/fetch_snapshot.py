import requests
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from crypto.snapshot_service import (
    SNAPSHOT_SOURCES,
    SnapshotSourceError,
    collect_market_snapshot,
)
from service import NoDataForAnalysisError


class Command(BaseCommand):
    help = "Fetch market data and save a snapshot in PostgreSQL."

    def add_arguments(self, parser):
        parser.add_argument(
            "--source",
            choices=SNAPSHOT_SOURCES,
            default="cmc",
            help="Market data source (default: cmc).",
        )

    def handle(self, *args, **options):
        try:
            result = collect_market_snapshot(source=options["source"], top=3)
        except (SnapshotSourceError, NoDataForAnalysisError) as exc:
            raise CommandError(str(exc)) from exc
        except requests.exceptions.RequestException as exc:
            raise CommandError("Не удалось получить данные из источника") from exc
        except DatabaseError as exc:
            raise CommandError("Не удалось сохранить снимок рынка") from exc

        self.stdout.write(
            self.style.SUCCESS(
                f"Snapshot {result['snapshot_id']}: "
                f"сохранено монет {result['coins_count']}"
            )
        )
