"""Заполнить пустую выделенную БД воспроизводимыми данными CRYPT-15."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError

from tools.crypt15.guard import require_owned, required

SNAPSHOTS = 500
SYMBOLS = ("BTC", "ETH", *(f"C{i:03}" for i in range(2, 100)))
ORIGIN = datetime(2020, 1, 1, tzinfo=UTC)
USERNAME = "crypt15_benchmark"
USER_COUNT = 32


def snapshot_time(number):
    return ORIGIN + timedelta(minutes=number // 2)


def price_fields(snapshot_number, symbol_number):
    symbol = SYMBOLS[symbol_number]
    price = (100 + 47 * symbol_number + 13 * snapshot_number % 251) / 8
    return {
        "symbol": symbol,
        "name": {"BTC": "Bitcoin", "ETH": "Ethereum"}.get(symbol, f"Coin {symbol}"),
        "price": price,
        "change_24h": ((snapshot_number + symbol_number * 3) % 31 - 15) / 4,
        "total_volume": float(1_000 + (snapshot_number * 7 + symbol_number * 31) % 503),
        "market_cap": price * (1_000 + 32 * symbol_number),
    }


def require_empty(connection):
    """Разрешены только таблицы миграций, типов и штатных разрешений Django."""
    allowed = {"django_migrations", "django_content_type", "auth_permission"}
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT tablename FROM pg_catalog.pg_tables "
            "WHERE schemaname = 'public' ORDER BY tablename"
        )
        names = [name for (name,) in cursor.fetchall()]
        for name in names:
            if name in allowed:
                continue
            table = connection.ops.quote_name(name)
            cursor.execute(f"SELECT EXISTS (SELECT 1 FROM public.{table})")
            if cursor.fetchone()[0]:
                raise ValueError("БД для seed должна быть пустой после миграций.")


class Command(BaseCommand):
    help = __doc__
    requires_system_checks = []

    def handle(self, *args, **options):
        from django.contrib.auth import get_user_model
        from django.contrib.auth.hashers import make_password
        from django.db import DatabaseError, connection, transaction

        from crypto.models import Balance, CoinPrice, Portfolio, Snapshot

        try:
            require_owned(connection, "source")
            password = required("CRYPT15_BENCH_PASSWORD")
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(%s)", [1503001])
                require_empty(connection)
                snapshots = Snapshot.objects.bulk_create(
                    [Snapshot(created_at=snapshot_time(i)) for i in range(SNAPSHOTS)]
                )
                for start in range(0, SNAPSHOTS, 10):
                    CoinPrice.objects.bulk_create(
                        [
                            CoinPrice(snapshot=snapshot, **price_fields(i, symbol))
                            for i, snapshot in enumerate(
                                snapshots[start : start + 10], start
                            )
                            for symbol in range(len(SYMBOLS))
                        ],
                        batch_size=1000,
                    )

                user_model = get_user_model()
                users = user_model.objects.bulk_create(
                    [
                        user_model(
                            username=USERNAME if i == 0 else f"crypt15_user_{i:02}",
                            password=make_password(password) if i == 0 else "!",
                            date_joined=ORIGIN,
                        )
                        for i in range(USER_COUNT)
                    ]
                )
                Balance.objects.bulk_create(
                    [Balance(user=user, amount=Decimal("100000")) for user in users]
                )
                Portfolio.objects.bulk_create(
                    [
                        Portfolio(
                            user=user,
                            symbol=SYMBOLS[lot % len(SYMBOLS)],
                            amount=Decimal(1 + lot % 4) / 4,
                            buy_price=Decimal(10 + lot),
                            bought_at=ORIGIN + timedelta(minutes=lot),
                        )
                        for user_index, user in enumerate(users)
                        for lot in range(200 if user_index == 0 else user_index)
                    ],
                    batch_size=1000,
                )
        except ValueError as exc:
            raise CommandError(str(exc)) from None
        except DatabaseError as exc:
            raise CommandError(
                f"Seed отклонён PostgreSQL ({type(exc).__name__})."
            ) from None

        self.stdout.write(
            f"snapshots={SNAPSHOTS} prices={SNAPSHOTS * len(SYMBOLS)} "
            f"users={USER_COUNT}"
        )
