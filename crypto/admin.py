from typing import TYPE_CHECKING

from django.contrib import admin

from .models import CoinPrice, Snapshot

# В runtime Django admin не поддерживает параметры типов базовых классов.
if TYPE_CHECKING:
    CoinPriceInlineBase = admin.TabularInline[CoinPrice, Snapshot]
    SnapshotAdminBase = admin.ModelAdmin[Snapshot]
else:
    CoinPriceInlineBase = admin.TabularInline
    SnapshotAdminBase = admin.ModelAdmin


class CoinPriceInline(CoinPriceInlineBase):
    model = CoinPrice
    extra = 0


@admin.register(Snapshot)
class SnapshotAdmin(SnapshotAdminBase):
    list_display = ("id", "created_at")
    inlines = (CoinPriceInline,)
