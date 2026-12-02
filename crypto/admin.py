import logging
from typing import TYPE_CHECKING

from django.contrib import admin
from django.db import transaction

from . import analytics_cache
from .models import CoinPrice, Snapshot

logger = logging.getLogger(__name__)


def _invalidate_after_commit() -> None:
    if not analytics_cache.invalidate_analytics():
        logger.warning("Инвалидация аналитики не подтверждена: кеш недоступен.")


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

    def save_related(self, request, form, formsets, change):
        # Снимок уже сохранен, а super сохраняет все изменения inline.
        super().save_related(request, form, formsets, change)
        transaction.on_commit(_invalidate_after_commit, using=form.instance._state.db)

    def delete_model(self, request, obj):
        using = obj._state.db
        super().delete_model(request, obj)
        transaction.on_commit(_invalidate_after_commit, using=using)

    def delete_queryset(self, request, queryset):
        super().delete_queryset(request, queryset)
        # Одна инвалидация на массовую операцию, включая каскадные удаления цен.
        transaction.on_commit(_invalidate_after_commit, using=queryset.db)
