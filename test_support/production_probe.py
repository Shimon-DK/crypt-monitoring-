"""Executed inside the network-isolated Linux container against real Gunicorn HTTP."""

import gzip
import json
import os
import re
import signal
import sys
import time
from http.client import HTTPConnection
from importlib.metadata import version
from pathlib import Path
from urllib.parse import quote_from_bytes, unquote_to_bytes, urlsplit

import django
from django.conf import settings
from django.contrib.staticfiles.storage import staticfiles_storage
from django.core.cache import cache
from rest_framework.throttling import AnonRateThrottle


def request(path, method="GET", headers=None):
    connection = HTTPConnection("127.0.0.1", 8000, timeout=3)
    try:
        connection.request(
            method, path, headers={"Host": "localhost", **(headers or {})}
        )
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def shared_throttling():
    assert sys.platform == "linux"
    stop_signal = signal.Signals["SIGSTOP"]
    continue_signal = signal.Signals["SIGCONT"]
    children = Path("/proc/1/task/1/children")
    workers = sorted(map(int, children.read_text().split()))
    assert len(workers) == 2
    key = AnonRateThrottle.cache_format % {"scope": "anon", "ident": "127.0.0.1"}
    cache.delete(key)
    assert cache.get(key) is None
    observations = []

    def stopped(pid):
        return (
            next(
                line.split()[1]
                for line in Path(f"/proc/{pid}/status").read_text().splitlines()
                if line.startswith("State:")
            )
            == "T"
        )

    def wait_stopped(pid, expected):
        deadline = time.monotonic() + 3
        while stopped(pid) != expected:
            assert time.monotonic() < deadline

    try:
        for active, paused in (workers, list(reversed(workers))):
            os.kill(paused, stop_signal)
            wait_stopped(paused, True)
            for _ in range(3):
                assert sorted(map(int, children.read_text().split())) == workers
                assert stopped(paused) and not stopped(active)
                status, headers, _ = request(
                    "/api/v1/", headers={"Accept": "application/json"}
                )
                assert stopped(paused)
                assert headers.get("Server", "").startswith("gunicorn")
                observations.append(
                    {"pid": active, "paused_pid": paused, "status": status}
                )
            os.kill(paused, continue_signal)
            wait_stopped(paused, False)
    finally:
        for pid in workers:
            try:
                os.kill(pid, continue_signal)
            except ProcessLookupError:
                pass
    assert sorted(map(int, children.read_text().split())) == workers
    assert [row["status"] for row in observations] == [200] * 5 + [429]
    assert len(cache.get(key)) == 5
    return {
        "master_pid": 1,
        "worker_pids": workers,
        "ip": "127.0.0.1",
        "requests": observations,
    }


def main():
    django.setup()
    cache_databases = {}
    for alias in ("default", "analytics"):
        location = settings.CACHES[alias]["LOCATION"]
        assert isinstance(location, str)
        cache_databases[alias] = urlsplit(location).path
    # Admin readiness doesn't spend the anonymous API request budget.
    for _ in range(80):
        try:
            if request("/admin/login/")[0] == 200:
                break
        except OSError:
            pass
        time.sleep(0.25)
    else:
        raise RuntimeError("Gunicorn did not become ready")

    root, headers, root_body = request(
        "/api/v1/", headers={"Accept": "application/json"}
    )
    snapshots, _, snapshot_body = request("/api/v1/snapshots/")
    docs, _, docs_body = request("/api/v1/docs/")
    schema, _, schema_body = request("/api/v1/schema/?format=json")
    # The fifth anonymous API request fits the existing 5/min quota.
    log_secrets = ["CRYPT11_URL_SECRET", "CRYPT11_REFERER_SECRET"]
    probe_status, _, probe_body = request(
        "/api/v1/coins/?access_token=" + log_secrets[0],
        headers={"Referer": "https://example.invalid/?key=" + log_secrets[1]},
    )
    # Unresolved routes do not spend the anonymous DRF request budget.
    log_controls = {}
    for name, encoded in {
        "lf": "%0a",
        "cr": "%0d",
        "crlf": "%0d%0a",
        "nul": "%00",
        "tab": "%09",
        "vertical_tab": "%0b",
        "form_feed": "%0c",
        "escape": "%1b",
        "delete": "%7f",
        "next_line": "%c2%85",
        "line_separator": "%e2%80%a8",
        "paragraph_separator": "%e2%80%a9",
        "space": "%20",
        "backslash": "%5c",
        "literal_escape": "%250a",
    }.items():
        marker = f"CRYPT11_LOG_{name.upper()}"
        path = f"/api/v1/{marker}/{encoded}FORGED%20200%200"
        status, _, body = request(
            path + "?access_token=" + log_secrets[0],
            headers={"Referer": "https://example.invalid/?key=" + log_secrets[1]},
        )
        # Independent expectation from the raw HTTP request target, not PATH_INFO.
        canonical_path = quote_from_bytes(unquote_to_bytes(path), safe="/")
        log_controls[name] = {
            "marker": marker,
            "status": status,
            "line": f"GET {canonical_path} {status} {len(body)}",
        }
    _, _, admin_body = request("/admin/login/")
    html = docs_body.decode()
    assets = {}
    for asset in (
        "admin/css/base.css",
        "admin/js/theme.js",
        "drf_spectacular_sidecar/swagger-ui-dist/swagger-ui.css",
        "drf_spectacular_sidecar/swagger-ui-dist/swagger-ui-bundle.js",
        "drf_spectacular_sidecar/swagger-ui-dist/swagger-ui-standalone-preset.js",
        "drf_spectacular_sidecar/swagger-ui-dist/favicon-32x32.png",
    ):
        url = staticfiles_storage.url(asset)
        status, asset_headers, content = request(url)
        compressed, compressed_headers, compressed_body = request(
            url, headers={"Accept-Encoding": "gzip"}
        )
        head, _, head_body = request(url, method="HEAD")
        cached, _, cached_body = request(
            url, headers={"If-None-Match": asset_headers.get("ETag", "")}
        )
        assets[asset] = {
            "status": status,
            "type": asset_headers.get("Content-Type", ""),
            "hashed": url != "/static/" + asset,
            "in_html": url
            in (admin_body.decode() if asset.startswith("admin/") else html),
            "nonempty": bool(content),
            "immutable": "immutable" in asset_headers.get("Cache-Control", ""),
            "head": head == 200 and not head_body,
            "conditional": cached == 304 and not cached_body,
            "gzip": compressed == 200
            and compressed_headers.get("Content-Encoding") == "gzip"
            and gzip.decompress(compressed_body) == content
            if asset.endswith((".css", ".js"))
            else None,
        }
    missing, _, missing_body = request("/api/v1/does-not-exist/")
    sources = re.findall(r'(?:src|href)=["\']([^"\']+)["\']', html)
    return {
        "django_redis_version": version("django-redis"),
        "cache_databases": cache_databases,
        "shared_throttling": shared_throttling(),
        "linux": sys.platform == "linux",
        "workers": len(Path("/proc/1/task/1/children").read_text().split()),
        "gunicorn": headers.get("Server", "").startswith("gunicorn"),
        "debug": settings.DEBUG,
        "storage": settings.STORAGES["staticfiles"]["BACKEND"],
        "root": root == 200 and "snapshots" in json.loads(root_body),
        "snapshots": snapshots == 200 and "results" in json.loads(snapshot_body),
        "docs": docs == 200 and "SwaggerUIBundle" in html,
        "local_assets": bool(sources)
        and all(url.startswith("/static/") for url in sources),
        "schema": schema == 200
        and "/api/v1/snapshots/" in json.loads(schema_body)["paths"],
        "safe_404": missing == 404
        and set(json.loads(missing_body)) == {"error", "code"},
        "assets": assets,
        "access_log_probe": {
            "success": probe_status == 200,
            "line": f"GET /api/v1/coins/ {probe_status} {len(probe_body)}",
            "secrets": log_secrets,
            "controls": log_controls,
        },
    }


if __name__ == "__main__":
    print(json.dumps(main()))
