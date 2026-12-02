"""Явные мутации только для изолированных RED/GREEN запусков pytest."""

import inspect
from functools import wraps

import pytest
from django.utils.decorators import method_decorator
from django.views.decorators.cache import cache_page
from django.views.decorators.vary import vary_on_headers


def pytest_addoption(parser):
    parser.addoption(
        "--cache-proof",
        choices=(
            "plain-publish",
            "checked-set",
            "no-vary",
            "frozen-revision",
            "client-revision",
            "no-store",
            "no-callback",
        ),
    )


@pytest.fixture(autouse=True)
def cache_proof(request, monkeypatch):
    mode = request.config.getoption("--cache-proof")
    if mode is None:
        return
    from django.core.cache import caches

    from crypto import analytics_cache as cache
    from crypto import snapshot_cache, views

    if mode in ("plain-publish", "checked-set"):

        def publish(*, revision, snapshot, data):
            backend = caches["analytics"]
            rank = cache._snapshot_rank(snapshot)
            if mode == "checked-set":
                state = backend.get(cache.STATE_KEY)
                if state is None or state["revision"] != revision:
                    return False
                if state["rank"] is not None and state["rank"] >= rank:
                    return False
            return backend.set(
                cache.STATE_KEY,
                {"revision": revision, "rank": rank, "data": data},
                timeout=cache.ANALYTICS_TTL,
            )

        monkeypatch.setattr(cache, "publish_analytics", publish)
        return
    if mode == "frozen-revision":
        monkeypatch.setattr(cache, "get_revision", lambda: "frozen-proof-revision")
        return
    if mode == "no-store":
        monkeypatch.setattr(views, "patch_cache_control", lambda *a, **k: None)
        return
    if mode == "no-callback":
        monkeypatch.setattr(
            snapshot_cache, "_require_revalidation", lambda response: None
        )
        return

    revision = snapshot_cache.snapshot_revision
    if mode == "client-revision":

        def revision(view):
            # Сохраняем весь исходный wrapper, меняя только источник ревизии.
            original = snapshot_cache.snapshot_revision(view)

            @wraps(view)
            def wrapped(request, *args, **kwargs):
                supplied = request.META.get(snapshot_cache.REVISION_META)
                if supplied is None:
                    return original(request, *args, **kwargs)
                with monkeypatch.context() as patch:
                    patch.setattr(cache, "get_revision", lambda: supplied)
                    return original(request, *args, **kwargs)

            return wrapped

    headers = [snapshot_cache.REVISION_HEADER]
    if mode == "no-vary":
        headers = []
    retrieve = inspect.unwrap(views.SnapshotViewSet.retrieve)
    retrieve = method_decorator(vary_on_headers(*headers))(retrieve)
    retrieve = method_decorator(
        cache_page(60 * 60, cache="analytics", key_prefix="snapshot-detail:v1")
    )(retrieve)
    monkeypatch.setattr(
        views.SnapshotViewSet, "retrieve", method_decorator(revision)(retrieve)
    )
