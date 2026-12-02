"""Новые HTTP-замеры CRYPT-12 и текущего дерева на собственных Docker-ресурсах."""

import hashlib
import io
import json
import math
import subprocess
import sys
import time
import zipfile
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from importlib.metadata import distributions
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

BASELINE = "542b4e19d103023cabdb4dc893ae7c2f8221fc02"
SAMPLES = 500


def probe():
    assert sys.platform == "linux" and Path("/.dockerenv").exists()
    import django

    django.setup()
    from django.core.cache import cache
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from rest_framework.test import APIClient
    from rest_framework.throttling import AnonRateThrottle

    from crypto.models import CoinPrice, Snapshot
    from crypto.serializers import (
        CoinPriceSerializer,
        MarketStatsSerializer,
        SnapshotDetailSerializer,
    )
    from crypto.services import get_market_stats, list_top_movers, list_volume_leaders

    assert not Snapshot.objects.exists() and not CoinPrice.objects.exists()
    for index in range(20):
        snapshot = Snapshot.objects.create(
            created_at=datetime(2026, 10, 1, tzinfo=UTC) + timedelta(hours=index)
        )
        CoinPrice.objects.bulk_create(
            [
                CoinPrice(
                    snapshot=snapshot,
                    name=f"Coin {coin}",
                    symbol=f"C{coin:04d}",
                    price=coin + index / 10,
                    change_24h=coin % 31 - 15,
                    total_volume=coin * 1000 + index,
                    market_cap=coin * 100000 + index,
                )
                for coin in range(1, 501)
            ]
        )
    assert Snapshot.objects.count() == 20 and CoinPrice.objects.count() == 10000
    latest = Snapshot.objects.order_by("-created_at", "-id").first()
    assert latest is not None
    endpoints = {
        "/api/v1/analytics/market-stats/": MarketStatsSerializer(
            get_market_stats()
        ).data,
        "/api/v1/analytics/top-movers/": CoinPriceSerializer(
            list_top_movers(), many=True
        ).data,
        "/api/v1/analytics/volume-leaders/": CoinPriceSerializer(
            list_volume_leaders(), many=True
        ).data,
        f"/api/v1/snapshots/{latest.pk}/": SnapshotDetailSerializer(latest).data,
    }
    throttle_key = AnonRateThrottle.cache_format % {
        "scope": "anon",
        "ident": "127.0.0.1",
    }

    def request(path):
        # Удаляем только квоту loopback в собственном Redis, вне интервала замера.
        cache.delete(throttle_key)
        client = HTTPConnection("127.0.0.1", 8000, timeout=10)
        try:
            started = time.perf_counter_ns()
            client.request(
                "GET", path, headers={"Host": "localhost", "Accept": "application/json"}
            )
            response = client.getresponse()
            body = response.read()
            elapsed = time.perf_counter_ns() - started
            assert response.status == 200 and json.loads(body) == endpoints[path]
            return elapsed / 1_000_000
        finally:
            client.close()

    def worker_pids():
        return sorted(map(int, Path("/proc/1/task/1/children").read_text().split()))

    workers = worker_pids()
    assert len(workers) == 2
    results = {}
    for path in endpoints:
        for _ in range(20):
            request(path)
        timings = sorted(request(path) for _ in range(SAMPLES))
        cache.delete(throttle_key)
        # Диагностика SQL выполняется отдельно, в процессе probe, не в Gunicorn.
        with CaptureQueriesContext(connection) as queries:
            response = APIClient().get(
                path,
                HTTP_HOST="localhost",
                HTTP_ACCEPT="application/json",
                REMOTE_ADDR="127.0.0.1",
            )
        assert response.status_code == 200 and response.json() == endpoints[path]
        results[path] = {
            "samples": SAMPLES,
            "p50_ms": timings[math.ceil(SAMPLES * 0.50) - 1],
            "p95_ms": timings[math.ceil(SAMPLES * 0.95) - 1],
            "sql": len(queries),
        }
    assert worker_pids() == workers
    return {
        "endpoints": results,
        "dataset_sha256": hashlib.sha256(
            json.dumps(endpoints, sort_keys=True).encode()
        ).hexdigest(),
        "workers": workers,
        "python": sys.version.split()[0],
        "packages": {
            item.metadata["Name"].lower(): item.version for item in distributions()
        },
    }


def main():
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    from test_support.isolation import TemporaryServices
    from test_support.production import gunicorn_application

    source = Path(__file__).read_text("utf-8")
    archive = subprocess.run(
        ["git", "archive", "--format=zip", BASELINE],
        cwd=root,
        capture_output=True,
        check=True,
    ).stdout
    report = {}
    with TemporaryDirectory(prefix="crypt13-latency-") as temporary:
        baseline = Path(temporary)
        with zipfile.ZipFile(io.BytesIO(archive)) as files:
            for entry in files.infolist():
                target = baseline / entry.filename
                if not target.resolve().is_relative_to(baseline.resolve()):
                    raise ValueError("Путь архива выходит за временный каталог.")
                if not entry.is_dir():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(files.read(entry))
        # Исторические requirements не фиксируют транзитивные зависимости.
        # Для обеих версий используем один фактический набор из текущего образа.
        for label, directory in (("working-tree", root), (BASELINE, baseline)):
            environment = TemporaryServices(internal=True)
            try:
                environment.start()
                with (
                    patch("test_support.production.ROOT", directory),
                    gunicorn_application(environment, environment.database) as app,
                ):
                    result = subprocess.run(
                        [
                            "docker",
                            "exec",
                            app,
                            "python",
                            "-B",
                            "-c",
                            source,
                            "--probe",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=300,
                        check=False,
                    )
                    if result.returncode:
                        raise RuntimeError(
                            "Изолированный HTTP probe завершился ошибкой."
                        )
                    report[label] = json.loads(result.stdout)
                    print(json.dumps({label: report[label]["endpoints"]}), flush=True)
                    if label == "working-tree":
                        (baseline / "requirements.txt").write_text(
                            "\n".join(
                                f"{name}=={value}"
                                for name, value in sorted(
                                    report[label]["packages"].items()
                                )
                            )
                            + "\n",
                            encoding="utf-8",
                        )
            finally:
                environment.close()
    before, after = report[BASELINE], report["working-tree"]
    for field in ("dataset_sha256", "python"):
        assert before[field] == after[field], field
    assert before["packages"] == after["packages"]
    assert all(row["sql"] == 2 for row in before["endpoints"].values())
    assert all(row["sql"] == 0 for row in after["endpoints"].values())
    print("Совпали данные, версии и SQL 2/0; собственные ресурсы удалены.")


if __name__ == "__main__":
    if sys.argv[1:] == ["--probe"]:
        print(json.dumps(probe()))
    elif not sys.argv[1:]:
        main()
    else:
        raise SystemExit("Используйте benchmark_cache.py без аргументов.")
