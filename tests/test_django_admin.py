import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from threading import Event, current_thread
from unittest.mock import Mock

import pytest
from django.contrib import admin
from django.contrib.auth.models import Permission
from django.contrib.messages import SUCCESS, get_messages
from django.db import connections, transaction
from django.urls import reverse
from django.utils import timezone
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from rest_framework.test import APIClient

from crypto import admin as crypto_admin
from crypto import analytics_cache as cache
from crypto.admin import CoinPriceInline, SnapshotAdmin
from crypto.models import CoinPrice, Snapshot
from crypto.snapshot_lock import SnapshotLock

pytestmark = pytest.mark.django_db(transaction=True)
COIN_FIELDS = ("name", "symbol", "price", "change_24h", "total_volume", "market_cap")
BASE_TIME = datetime(2026, 10, 9, 12, tzinfo=UTC)


@pytest.fixture
def snapshots():
    older = Snapshot.objects.create(created_at=BASE_TIME - timedelta(days=1))
    latest = Snapshot.objects.create(created_at=BASE_TIME)
    for snapshot, value in ((older, 10), (latest, 20)):
        CoinPrice.objects.create(
            snapshot=snapshot,
            name="Bitcoin",
            symbol="BTC",
            price=value,
            change_24h=value,
            total_volume=value,
            market_cap=value,
        )
    return older, latest


def form_payload(snapshot, *, created_at=None, extra_prices=()):
    rows = [
        {"id": price.pk, **{name: getattr(price, name) for name in COIN_FIELDS}}
        for price in (snapshot.prices.order_by("id") if snapshot.pk is not None else [])
    ]
    initial = len(rows)
    rows.extend(extra_prices)
    at = timezone.localtime(
        created_at if created_at is not None else snapshot.created_at
    )
    data = {
        "created_at_0": at.strftime("%Y-%m-%d"),
        "created_at_1": at.strftime("%H:%M:%S"),
        "prices-TOTAL_FORMS": str(len(rows)),
        "prices-INITIAL_FORMS": str(initial),
        "prices-MIN_NUM_FORMS": "0",
        "prices-MAX_NUM_FORMS": "1000",
        "_save": "Save",
    }
    for index, row in enumerate(rows):
        for name, value in row.items():
            data[f"prices-{index}-{name}"] = str(value)
    return data


def post_change(client, snapshot, data=None):
    return client.post(
        reverse("admin:crypto_snapshot_change", args=[snapshot.pk]),
        form_payload(snapshot) if data is None else data,
    )


def warm_cache():
    data = cache.get_analytics()
    revision, _ = cache.read_analytics()
    assert revision is not None
    return revision, data


def assert_invalidated(previous_revision):
    revision, data = cache.read_analytics()
    assert revision is not None and revision != previous_revision
    assert data is None
    return revision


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


@pytest.mark.parametrize("which", [0, 1])
def test_snapshot_date_change_invalidates_after_commit(
    admin_client, snapshots, which, monkeypatch
):
    snapshot = snapshots[which]
    revision, _ = warm_cache()
    invalidate = Mock(wraps=cache.invalidate_analytics)
    monkeypatch.setattr(cache, "invalidate_analytics", invalidate)
    changed = BASE_TIME + timedelta(days=-2 if which == 0 else 2)
    response = post_change(
        admin_client, snapshot, form_payload(snapshot, created_at=changed)
    )
    assert response.status_code == 302
    assert any(
        message.level == SUCCESS for message in get_messages(response.wsgi_request)
    )
    snapshot.refresh_from_db()
    assert snapshot.created_at == changed
    invalidate.assert_called_once_with()
    assert_invalidated(revision)


def test_admin_add_snapshot_invalidates_without_inline_rows(admin_client):
    revision, previous = warm_cache()
    unsaved = Snapshot(created_at=BASE_TIME)
    response = admin_client.post(
        reverse("admin:crypto_snapshot_add"), form_payload(unsaved)
    )
    assert response.status_code == 302 and Snapshot.objects.count() == 1
    assert_invalidated(revision)
    assert cache.get_analytics() == previous  # Снимок без цен сохраняет null и [].


@pytest.mark.parametrize("operation", ["add", "change", "delete"])
def test_inline_price_changes_invalidate_once(
    admin_client, snapshots, monkeypatch, operation
):
    latest = snapshots[1]
    revision, previous = warm_cache()
    invalidate = Mock(wraps=cache.invalidate_analytics)
    monkeypatch.setattr(cache, "invalidate_analytics", invalidate)
    if operation == "add":
        values = {name: "50" for name in COIN_FIELDS}
        values.update(id="", name="Ethereum", symbol="ETH")
        data = form_payload(latest, extra_prices=[values])
    else:
        data = form_payload(latest)
        data["prices-0-price" if operation == "change" else "prices-0-DELETE"] = (
            "99" if operation == "change" else "on"
        )
    response = post_change(admin_client, latest, data)
    assert response.status_code == 302
    invalidate.assert_called_once_with()
    assert_invalidated(revision)
    current = cache.get_analytics()
    assert current != previous and current == cache.build_analytics(latest)
    expected_count = {"add": 2, "change": 1, "delete": 0}[operation]
    assert latest.prices.count() == expected_count


@pytest.mark.parametrize("bulk", [False, True])
def test_admin_snapshot_deletion_invalidates_once_and_cascades_prices(
    admin_client, snapshots, monkeypatch, bulk
):
    revision, _ = warm_cache()
    invalidate = Mock(wraps=cache.invalidate_analytics)
    monkeypatch.setattr(cache, "invalidate_analytics", invalidate)
    if bulk:
        response = admin_client.post(
            reverse("admin:crypto_snapshot_changelist"),
            {
                "action": "delete_selected",
                "_selected_action": [row.pk for row in snapshots],
                "post": "yes",
            },
        )
    else:
        response = admin_client.post(
            reverse("admin:crypto_snapshot_delete", args=[snapshots[1].pk]),
            {"post": "yes"},
        )
    assert response.status_code == 302
    assert any(
        message.level == SUCCESS for message in get_messages(response.wsgi_request)
    )
    invalidate.assert_called_once_with()
    assert_invalidated(revision)
    assert Snapshot.objects.count() == (0 if bulk else 1)
    assert CoinPrice.objects.count() == (0 if bulk else 1)
    latest = Snapshot.objects.order_by("-created_at", "-id").first()
    assert cache.get_analytics() == cache.build_analytics(latest)


def test_external_transaction_defers_invalidation(admin_client, snapshots, monkeypatch):
    latest = snapshots[1]
    revision, previous = warm_cache()
    invalidate = Mock(wraps=cache.invalidate_analytics)
    monkeypatch.setattr(cache, "invalidate_analytics", invalidate)
    data = form_payload(latest)
    data["prices-0-price"] = "99"
    with transaction.atomic():
        assert post_change(admin_client, latest, data).status_code == 302
        invalidate.assert_not_called()
        assert cache.read_analytics() == (revision, previous)
    invalidate.assert_called_once_with()
    assert_invalidated(revision)


@pytest.mark.parametrize("operation", ["save", "delete", "bulk"])
def test_outer_rollback_preserves_database_and_cache(
    admin_client, snapshots, monkeypatch, operation
):
    latest = snapshots[1]
    revision, previous = warm_cache()
    invalidate = Mock(wraps=cache.invalidate_analytics)
    monkeypatch.setattr(cache, "invalidate_analytics", invalidate)
    with pytest.raises(RuntimeError, match="rollback"):
        with transaction.atomic():
            if operation == "save":
                data = form_payload(latest)
                data["prices-0-price"] = "99"
                response = post_change(admin_client, latest, data)
            elif operation == "delete":
                response = admin_client.post(
                    reverse("admin:crypto_snapshot_delete", args=[latest.pk]),
                    {"post": "yes"},
                )
            else:
                response = admin_client.post(
                    reverse("admin:crypto_snapshot_changelist"),
                    {
                        "action": "delete_selected",
                        "_selected_action": [row.pk for row in snapshots],
                        "post": "yes",
                    },
                )
            assert response.status_code == 302
            invalidate.assert_not_called()
            raise RuntimeError("rollback")
    invalidate.assert_not_called()
    assert cache.read_analytics() == (revision, previous)
    assert Snapshot.objects.count() == 2 and latest.prices.get().price == 20


def test_admin_internal_rollback_does_not_invalidate(
    admin_client, snapshots, monkeypatch
):
    latest = snapshots[1]
    revision, previous = warm_cache()
    model_admin = admin.site._registry[Snapshot]
    monkeypatch.setattr(
        model_admin, "response_change", Mock(side_effect=RuntimeError("rollback"))
    )
    data = form_payload(latest)
    data["prices-0-price"] = "99"
    with pytest.raises(RuntimeError, match="rollback"):
        post_change(admin_client, latest, data)
    assert cache.read_analytics() == (revision, previous)
    assert latest.prices.get().price == 20


def test_rebuild_after_admin_change_has_zero_sql_hits(
    admin_client, snapshots, api_url, django_assert_num_queries
):
    latest = snapshots[1]
    warm_cache()
    data = form_payload(latest)
    data["prices-0-price"] = "99"
    assert post_change(admin_client, latest, data).status_code == 302
    expected = cache.build_analytics(latest)
    client = APIClient()  # Отдельный анонимный клиент без admin session cookie.
    with django_assert_num_queries(4):
        miss = client.get(api_url("market-stats"))
    assert miss.status_code == 200 and miss.json() == expected["market_stats"]
    for endpoint, metric in (
        ("market-stats", "market_stats"),
        ("top-movers", "top_movers"),
        ("volume-leaders", "volume_leaders"),
    ):
        with django_assert_num_queries(0):
            response = client.get(api_url(endpoint))
        assert response.status_code == 200 and response.json() == expected[metric]
    ttl = cache._connection().ttl(cache._key())
    assert isinstance(ttl, int) and 4190 <= ttl <= 4200


@pytest.mark.parametrize("error", [RedisConnectionError, RedisTimeoutError])
def test_redis_failure_keeps_successful_admin_write_and_bounded_cache(
    admin_client, snapshots, monkeypatch, caplog, error
):
    latest = snapshots[1]
    revision, previous = warm_cache()
    redis_client = cache._connection()
    key = cache._key()
    redis_client.expire(key, 100)
    secret = "CRYPT13_ADMIN_REDIS_SECRET"
    data = form_payload(latest)
    data["prices-0-price"] = "99"
    with monkeypatch.context() as fault:
        fault.setattr(cache, "_connection", Mock(side_effect=error(secret)))
        response = post_change(admin_client, latest, data)
    assert response.status_code == 302 and latest.prices.get().price == 99
    assert cache.read_analytics() == (revision, previous)
    ttl = redis_client.ttl(key)
    assert isinstance(ttl, int) and 0 < ttl <= 100
    assert secret not in caplog.text and "Инвалидация аналитики" in caplog.text
    redis_client.delete(key)
    assert cache.get_analytics() == cache.build_analytics(latest)


def test_invalidation_preserves_all_other_redis_databases_and_keys(
    admin_client, snapshots, isolated_services
):
    warm_cache()
    with ExitStack() as stack:
        clients = [
            stack.enter_context(Redis.from_url(isolated_services.redis_url(number)))
            for number in range(5)
        ]
        keys = [f"crypt13-admin-owned-sentinel:{number}" for number in range(5)]
        try:
            for client, key in zip(clients, keys, strict=True):
                client.set(key, "preserved")
            before = [
                {key: client.dump(key) for key in client.scan_iter()}
                for client in clients[:4]
            ]
            assert post_change(admin_client, snapshots[1]).status_code == 302
            after = [
                {key: client.dump(key) for key in client.scan_iter()}
                for client in clients[:4]
            ]
            assert bool(before == after)
            assert all(
                client.get(key) == b"preserved"
                for client, key in zip(clients, keys, strict=True)
            )
        finally:
            for client, key in zip(clients, keys, strict=True):
                client.delete(key)


@pytest.mark.parametrize(
    "role, status", [("user", 302), ("staff", 403), ("viewer", 403), ("editor", 302)]
)
def test_standard_admin_permissions_still_control_writes(
    client, django_user_model, snapshots, role, status
):
    user = django_user_model.objects.create_user(username=role, is_staff=role != "user")
    codenames = []
    if role == "viewer":
        codenames = ["view_snapshot", "view_coinprice"]
    elif role == "editor":
        codenames = ["change_snapshot", "change_coinprice"]
    user.user_permissions.set(
        Permission.objects.filter(
            content_type__app_label="crypto", codename__in=codenames
        )
    )
    client.force_login(user)
    revision, previous = warm_cache()
    latest = snapshots[1]
    data = form_payload(latest)
    data["prices-0-price"] = "99"
    response = post_change(client, latest, data)
    assert response.status_code == status
    assert latest.prices.get().price == (99 if role == "editor" else 20)
    if role == "editor":
        assert_invalidated(revision)
    else:
        assert cache.read_analytics() == (revision, previous)


@pytest.mark.parametrize("producer", ["http", "celery"])
def test_admin_invalidation_fences_inflight_calculations(
    admin_client, snapshots, api_url, monkeypatch, producer
):
    latest = snapshots[1]
    selected, resume = Event(), Event()
    build = cache.build_analytics
    main_thread = current_thread()

    def pause_old_data(snapshot):
        data = build(snapshot)
        if current_thread() is not main_thread:
            selected.set()
            assert resume.wait(timeout=15)
        return data

    def calculate():
        try:
            if producer == "http":
                response = APIClient().get(
                    api_url("market-stats"), REMOTE_ADDR="192.0.2.77"
                )
                assert response.status_code == 200
                return response.json()
            with SnapshotLock() as lease:
                assert lease.acquired
                return cache.refresh_analytics(
                    latest.pk, ensure_owned=lease.ensure_owned
                )
        finally:
            connections.close_all()

    monkeypatch.setattr(cache, "build_analytics", pause_old_data)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(calculate)
        try:
            assert selected.wait(timeout=10)
            old_revision, _ = cache.read_analytics()
            data = form_payload(latest)
            data["prices-0-price"] = "99"
            assert post_change(admin_client, latest, data).status_code == 302
            assert_invalidated(old_revision)
            expected = cache.get_analytics()
        finally:
            resume.set()
        result = future.result(timeout=15)
    assert result == (expected["market_stats"] if producer == "http" else False)
    assert cache.read_analytics()[1] == expected


def test_admin_invalidation_after_expiry_fences_old_revision(admin_client, snapshots):
    revision, previous = warm_cache()
    redis_client = cache._connection()
    key = cache._key()
    redis_client.pexpire(key, 1)
    for _ in range(100):
        if not redis_client.exists(key):
            break
        time.sleep(0.01)
    assert not redis_client.exists(key)
    data = form_payload(snapshots[1])
    data["prices-0-price"] = "99"
    assert post_change(admin_client, snapshots[1], data).status_code == 302
    assert_invalidated(revision)
    assert not cache.publish_analytics(
        revision=revision, snapshot=snapshots[1], data=previous
    )
    assert cache.get_analytics() == cache.build_analytics(snapshots[1])


def test_application_errors_in_invalidation_are_not_hidden(monkeypatch):
    monkeypatch.setattr(
        cache, "invalidate_analytics", Mock(side_effect=RuntimeError("program error"))
    )
    with pytest.raises(RuntimeError, match="program error"):
        crypto_admin._invalidate_after_commit()


def test_date_decrease_allows_refresh_of_lower_rank_after_admin_commit(
    admin_client, snapshots
):
    older, latest = snapshots
    revision, previous = warm_cache()
    data = form_payload(latest, created_at=BASE_TIME - timedelta(days=2))
    assert post_change(admin_client, latest, data).status_code == 302
    assert_invalidated(revision)
    with SnapshotLock() as lease:
        assert lease.acquired
        assert cache.refresh_analytics(older.pk, ensure_owned=lease.ensure_owned)
    assert cache.read_analytics()[1] == cache.build_analytics(older)
    assert cache.read_analytics()[1] != previous


def test_invalid_inline_does_not_save_or_invalidate(admin_client, snapshots):
    latest = snapshots[1]
    revision, previous = warm_cache()
    data = form_payload(latest, created_at=BASE_TIME + timedelta(days=1))
    data["prices-0-price"] = "-1"
    response = post_change(admin_client, latest, data)
    assert response.status_code == 200
    latest.refresh_from_db()
    assert latest.created_at == BASE_TIME and latest.prices.get().price == 20
    assert cache.read_analytics() == (revision, previous)


def detail_reader(api_url, snapshot):
    client = APIClient()
    url = api_url("snapshot-detail", pk=snapshot.pk)
    response = client.get(url)
    assert response.status_code == 200
    return client, url, response.json()


@pytest.mark.parametrize("operation", ["date", "add", "change", "delete"])
def test_admin_commit_invalidates_detail_and_rebuild_has_zero_sql_hit(
    admin_client, snapshots, api_url, django_assert_num_queries, operation
):
    latest = snapshots[1]
    client, url, previous = detail_reader(api_url, latest)
    if operation == "date":
        data = form_payload(latest, created_at=BASE_TIME - timedelta(days=2))
    elif operation == "add":
        row = dict.fromkeys(COIN_FIELDS, "50")
        row.update(id="", name="Ethereum", symbol="ETH")
        data = form_payload(latest, extra_prices=[row])
    else:
        data = form_payload(latest)
        data["prices-0-price" if operation == "change" else "prices-0-DELETE"] = (
            "99" if operation == "change" else "on"
        )
    with transaction.atomic():
        assert post_change(admin_client, latest, data).status_code == 302
        with django_assert_num_queries(0):
            assert client.get(url).json() == previous
    with django_assert_num_queries(2):
        current = client.get(url)
    assert current.status_code == 200 and current.json() != previous
    with django_assert_num_queries(0):
        assert client.get(url).json() == current.json()
    if operation == "date":
        assert current.json()["created_at"] != previous["created_at"]
    else:
        assert (
            len(current.json()["prices"])
            == {"add": 2, "change": 1, "delete": 0}[operation]
        )
        if operation == "change":
            assert current.json()["prices"][0]["price"] == 99


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("rollback", [False, True])
def test_detail_after_admin_delete_or_rollback(
    admin_client, snapshots, api_url, django_assert_num_queries, bulk, rollback
):
    readers = [detail_reader(api_url, row) for row in snapshots]
    with transaction.atomic():
        if bulk:
            response = admin_client.post(
                reverse("admin:crypto_snapshot_changelist"),
                {
                    "action": "delete_selected",
                    "_selected_action": [row.pk for row in snapshots],
                    "post": "yes",
                },
            )
        else:
            response = admin_client.post(
                reverse("admin:crypto_snapshot_delete", args=[snapshots[1].pk]),
                {"post": "yes"},
            )
        assert response.status_code == 302
        if rollback:
            transaction.set_rollback(True)
    for index, (client, url, previous) in enumerate(readers):
        if rollback:
            with django_assert_num_queries(0):
                assert client.get(url).json() == previous
        else:
            response = client.get(url)
            assert response.status_code == (404 if bulk or index == 1 else 200)


def test_detail_admin_edit_rollback_preserves_warm_page(
    admin_client, snapshots, api_url, django_assert_num_queries
):
    latest = snapshots[1]
    client, url, previous = detail_reader(api_url, latest)
    with transaction.atomic():
        data = form_payload(latest)
        data["prices-0-price"] = "99"
        assert post_change(admin_client, latest, data).status_code == 302
        transaction.set_rollback(True)
    with django_assert_num_queries(0):
        assert client.get(url).json() == previous


@pytest.mark.parametrize("operation", ["edit", "delete", "repeat"])
def test_inflight_detail_cannot_repopulate_current_revision(
    admin_client, snapshots, api_url, monkeypatch, operation
):
    from crypto.serializers import SnapshotDetailSerializer

    latest = snapshots[1]
    url = api_url("snapshot-detail", pk=latest.pk)
    captured, resume = Event(), Event()
    serialize = SnapshotDetailSerializer.to_representation
    main_thread = current_thread()

    def pause_old_response(self, instance):
        data = serialize(self, instance)
        if current_thread() is not main_thread:
            captured.set()
            assert resume.wait(timeout=15)
        return data

    def slow_request():
        try:
            return APIClient().get(url, REMOTE_ADDR="192.0.2.83")
        finally:
            connections.close_all()

    monkeypatch.setattr(
        SnapshotDetailSerializer, "to_representation", pause_old_response
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(slow_request)
        try:
            assert captured.wait(timeout=10)
            if operation == "delete":
                assert (
                    admin_client.post(
                        reverse("admin:crypto_snapshot_delete", args=[latest.pk]),
                        {"post": "yes"},
                    ).status_code
                    == 302
                )
            else:
                for value in [99, 123] if operation == "repeat" else [99]:
                    data = form_payload(latest)
                    data["prices-0-price"] = str(value)
                    assert post_change(admin_client, latest, data).status_code == 302
            current = APIClient().get(url)
        finally:
            resume.set()
        old = future.result(timeout=15)
    assert old.status_code == 200 and old.json()["prices"][0]["price"] == 20
    after = APIClient().get(url)
    assert after.status_code == current.status_code
    assert after.json() == current.json()
    assert after.status_code == (404 if operation == "delete" else 200)
    if operation != "delete":
        assert after.json()["prices"][0]["price"] == (
            123 if operation == "repeat" else 99
        )
