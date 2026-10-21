from django.core.management.base import BaseCommand, CommandError
from kombu.exceptions import OperationalError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError

from crypto.snapshot_service import SNAPSHOT_SOURCES
from crypto.tasks import collect_snapshot


class Command(BaseCommand):
    help = "Ставит сбор снимка рынка в очередь Celery."

    def add_arguments(self, parser):
        parser.add_argument(
            "--source",
            choices=SNAPSHOT_SOURCES,
            default="cmc",
            help="Источник рыночных данных, по умолчанию cmc.",
        )

    def handle(self, *args, **options):
        source = options["source"]
        if source not in SNAPSHOT_SOURCES:
            raise CommandError("source должен быть coingecko или cmc")
        try:
            task = collect_snapshot.delay(source=source, top=3)
        except (OperationalError, RedisError, OSError) as exc:
            raise CommandError("Не удалось поставить сбор снимка в очередь.") from exc
        except RuntimeError as exc:
            if not isinstance(
                exc.__cause__, (RedisConnectionError, RedisTimeoutError)
            ):
                raise
            raise CommandError("Не удалось поставить сбор снимка в очередь.") from exc

        self.stdout.write(self.style.SUCCESS(f"Задача поставлена в очередь: {task.id}"))
