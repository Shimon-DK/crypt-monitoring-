from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models.functions import Lower, Upper
from django.utils import timezone

SYMBOL_MAX_LENGTH = 20


class Snapshot(models.Model):
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [
            models.Index(
                fields=["created_at", "id"], name="crypt_snapshot_created_id_idx"
            ),
        ]

    def __str__(self) -> str:
        return f"Snapshot {self.pk}"


class CoinPrice(models.Model):
    snapshot = models.ForeignKey(
        Snapshot,
        related_name="prices",
        on_delete=models.CASCADE,
    )
    name = models.CharField(max_length=100)
    symbol = models.CharField(max_length=SYMBOL_MAX_LENGTH)
    price = models.FloatField()
    change_24h = models.FloatField()
    total_volume = models.FloatField()
    market_cap = models.FloatField()

    def __str__(self) -> str:
        return self.symbol

    class Meta:
        indexes = [
            models.Index(
                Upper("symbol"),
                models.F("snapshot"),
                name="crypt_coinprice_upper_snap_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                models.F("snapshot"),
                Lower("symbol"),
                name="crypto_coinprice_snapshot_symbol_ci_uniq",
            ),
            models.CheckConstraint(
                condition=models.Q(price__gte=0),
                name="crypto_coinprice_price_nonnegative",
            ),
            models.CheckConstraint(
                condition=models.Q(total_volume__gte=0),
                name="crypto_coinprice_total_volume_nonnegative",
            ),
            models.CheckConstraint(
                condition=models.Q(market_cap__gte=0),
                name="crypto_coinprice_market_cap_nonnegative",
            ),
        ]


class WatchlistItem(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="watchlist_items",
    )
    symbol = models.CharField(max_length=SYMBOL_MAX_LENGTH)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "symbol"],
                name="crypto_watchlistitem_user_symbol_uniq",
            ),
        ]


class Balance(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="balance",
    )
    amount = models.DecimalField(
        max_digits=60,
        decimal_places=30,
        default=Decimal("0"),
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gte=0),
                name="crypto_balance_amount_nonnegative",
            ),
        ]


class Portfolio(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="portfolio_positions",
    )
    symbol = models.CharField(max_length=SYMBOL_MAX_LENGTH)
    amount = models.DecimalField(max_digits=30, decimal_places=18)
    buy_price = models.DecimalField(max_digits=30, decimal_places=12)
    bought_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=0),
                name="crypto_portfolio_amount_positive",
            ),
            models.CheckConstraint(
                condition=models.Q(buy_price__gt=0),
                name="crypto_portfolio_buy_price_positive",
            ),
            models.CheckConstraint(
                condition=~models.Q(symbol=""),
                name="crypto_portfolio_symbol_nonempty",
            ),
            models.CheckConstraint(
                condition=models.Q(symbol=Upper("symbol")),
                name="crypto_portfolio_symbol_uppercase",
            ),
        ]
