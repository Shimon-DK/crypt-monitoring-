from django.contrib import admin

from crypto.admin import CoinPriceInline, SnapshotAdmin
from crypto.models import CoinPrice, Snapshot


def test_only_snapshot_is_registered_in_crypto_admin():
    assert type(admin.site._registry[Snapshot]) is SnapshotAdmin
    assert CoinPrice not in admin.site._registry


def test_snapshot_admin_list_display():
    assert admin.site._registry[Snapshot].list_display == ("id", "created_at")


def test_coin_prices_are_tabular_inlines_on_snapshot():
    assert SnapshotAdmin.inlines == (CoinPriceInline,)
    assert issubclass(CoinPriceInline, admin.TabularInline)

    inline = CoinPriceInline(Snapshot, admin.site)
    assert inline.model is CoinPrice
    assert inline.extra == 0


def test_admin_uses_standard_editable_permissions():
    for admin_class in (SnapshotAdmin, CoinPriceInline):
        assert admin_class.readonly_fields == ()
        for permission in (
            "has_add_permission",
            "has_change_permission",
            "has_delete_permission",
        ):
            assert permission not in admin_class.__dict__

    assert CoinPriceInline.can_delete is True
