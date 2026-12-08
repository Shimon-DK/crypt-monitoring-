"""Снять HTTP, точные SQL и снимки данных в выделенном контейнере."""

import argparse
import json
import os
import subprocess
from decimal import Decimal
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from wsgiref.simple_server import WSGIRequestHandler, make_server

from tools.crypt15.artifacts import (
    APPLICATION_TABLE,
    MARKET_TABLES,
    TRADE_TABLES,
    encode_param,
    sequence_state,
    table_state,
    write_json,
)
from tools.crypt15.guard import require_owned, required


class QuietHandler(WSGIRequestHandler):
    def log_message(self, format, *args):
        pass


class Trace:
    def __init__(self, app, connection):
        self.app = app
        self.connection = connection
        self.statements = []

    def __call__(self, environ, start_response):
        if environ["PATH_INFO"] == "/api/v1/token/":
            return self.app(environ, start_response)
        with self.connection.execute_wrapper(self.record):
            return self.app(environ, start_response)

    def record(self, execute, sql, params, many, context):
        if not isinstance(sql, str):
            raise TypeError("Ожидался текст SQL.")
        self.statements.append(
            {"sql": sql, "params": encode_param(params), "many": many}
        )
        return execute(sql, params, many, context)


def dump_database(connection, output, phase):
    require_owned(connection, "source")
    settings = connection.settings_dict
    environment = {
        name: value for name, value in os.environ.items() if not name.startswith("PG")
    }
    environment.update(
        PGHOST=settings["HOST"],
        PGPORT=str(settings["PORT"]),
        PGDATABASE=settings["NAME"],
        PGUSER=settings["USER"],
        PGPASSWORD=settings["PASSWORD"],
        PGOPTIONS="-c pg_stat_statements.track=none",
    )
    target = output / f"{phase}.dump"
    result = subprocess.run(
        ["pg_dump", "--no-password", "--format=custom", "--file", str(target)],
        env=environment,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"pg_dump {phase}: код {result.returncode}.")
    return {
        "sequences": sequence_state(connection),
        "tables": table_state(connection, MARKET_TABLES + TRADE_TABLES),
    }


def raw_top10(connection):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT COALESCE(json_agg(row_to_json(top_rows) "
            "ORDER BY mean_exec_time DESC, queryid), '[]'::json)::text "
            "FROM (SELECT * FROM pg_stat_statements WHERE dbid = "
            "(SELECT oid FROM pg_database WHERE datname = current_database()) "
            "ORDER BY mean_exec_time DESC, queryid LIMIT 10) AS top_rows"
        )
        return cursor.fetchone()[0]


def reset_statistics(connection):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_stat_statements_reset(0::oid, oid, 0::bigint) "
            "FROM pg_database WHERE datname = current_database()"
        )


def run(output):
    os.environ["DJANGO_SETTINGS_MODULE"] = "tools.crypt15.settings"
    from django.core.wsgi import get_wsgi_application
    from django.db import connection

    application = get_wsgi_application()

    from crypto.analytics_cache import invalidate_analytics
    from crypto.management.commands.seed_crypt15 import USERNAME
    from crypto.models import CoinPrice, Portfolio, Snapshot

    require_owned(connection, "source")
    # Управление стендом идёт через отдельное соединение от HTTP-потока.
    with connection.cursor() as cursor:
        cursor.execute("SET pg_stat_statements.track = 'none'")
    if Snapshot.objects.count() != 500 or CoinPrice.objects.count() != 50_000:
        raise ValueError("Для прогона требуется исходный seed CRYPT-15.")
    snapshot_id = Snapshot.objects.order_by("-created_at", "-id").values_list(
        "pk", flat=True
    )[0]
    output.mkdir(parents=False, exist_ok=False)
    source_state = {"reads": dump_database(connection, output, "reads")}
    reset_statistics(connection)

    trace = Trace(application, connection)
    results = []
    with make_server("127.0.0.1", 0, trace, handler_class=QuietHandler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        client = HTTPConnection("127.0.0.1", server.server_port, timeout=30)
        token = None

        def request(label, path, status=200, data=None, phase="reads", miss=False):
            if miss and not invalidate_analytics():
                raise RuntimeError(f"Redis не подтвердил сброс ревизии для {label}.")
            headers = {"Accept": "application/json"}
            method = "GET"
            body = None
            if data is not None:
                method = "POST"
                body = json.dumps(data)
                headers["Content-Type"] = "application/json"
            if token:
                headers["Authorization"] = f"Bearer {token}"
            trace.statements = []
            client.request(method, f"/api/v1/{path}", body, headers)
            response = client.getresponse()
            payload = response.read()
            if response.status != status:
                raise RuntimeError(
                    f"{label}: HTTP {response.status}, ожидался {status}."
                )
            if label == "jwt":
                return json.loads(payload)["access"]
            queries = trace.statements
            application_sql = [q for q in queries if APPLICATION_TABLE.search(q["sql"])]
            expected_miss_queries = 2 if label == "snapshot-detail" else 4
            if miss and len(application_sql) != expected_miss_queries:
                raise RuntimeError(
                    f"{label}: число SQL промаха {len(application_sql)}."
                )
            if not application_sql:
                raise RuntimeError(f"{label}: прикладной SQL отсутствует.")
            results.append(
                {
                    "label": label,
                    "phase": phase,
                    "method": method,
                    "path": path,
                    "status": status,
                    "statements": queries,
                }
            )
            if label in {"top-movers", "volume-leaders"}:
                with (output / f"{label}.json").open("xb") as file:
                    file.write(payload)
            return json.loads(payload)

        try:
            token = request(
                "jwt",
                "token/",
                data={
                    "username": USERNAME,
                    "password": required("CRYPT15_BENCH_PASSWORD"),
                },
            )
            request("snapshots", "snapshots/?page=1")
            request("snapshots-by-cap", "snapshots/?ordering=-total_market_cap&page=1")
            request("snapshot-detail", f"snapshots/{snapshot_id}/", miss=True)
            request("coins", "coins/")
            request("coins-search", "coins/?search=btc")
            page = request(
                "coins-filter", "coins/?symbol=BTC&min_price=1&max_price=1000"
            )
            next_path = page["next"].split("/api/v1/", 1)[1]
            request("coins-next", next_path)
            for label in ("market-stats", "top-movers", "volume-leaders"):
                request(label, f"analytics/{label}/", miss=True)
            request("portfolio-list", "portfolio/?page=1")
            request("portfolio-summary", "portfolio/summary/")

            source_state["buy"] = dump_database(connection, output, "buy")
            bought = request(
                "buy", "portfolio/buy/", 201, {"symbol": "BTC", "amount": "1"}, "buy"
            )
            position_id = bought["position"]["id"]
            if (
                bought["position"]["symbol"] != "BTC"
                or Decimal(bought["position"]["amount"]) != 1
            ):
                raise RuntimeError("Ответ buy не соответствует заданной позиции.")

            source_state["partial"] = dump_database(connection, output, "partial")
            partial = request(
                "sell-partial",
                "portfolio/sell/",
                data={
                    "position_id": position_id,
                    "amount": "0.25",
                },
                phase="partial",
            )
            if Decimal(partial["remaining_amount"]) != Decimal("0.75"):
                raise RuntimeError("Неверный остаток после частичной продажи.")

            source_state["full"] = dump_database(connection, output, "full")
            full = request(
                "sell-full",
                "portfolio/sell/",
                data={
                    "position_id": position_id,
                    "amount": "0.75",
                },
                phase="full",
            )
            if (
                full["remaining_amount"] is not None
                or Portfolio.objects.filter(pk=position_id).exists()
            ):
                raise RuntimeError("Полностью проданная позиция сохранилась.")
        finally:
            client.close()
            server.shutdown()
            worker.join()

    with (output / "pg-stat-statements-top10.json").open(
        "x", encoding="utf-8", newline=""
    ) as file:
        file.write(raw_top10(connection))
    write_json(output / "source-state.json", source_state)
    write_json(output / "http-sql.json", results)
    write_json(
        output / "application-sql.json",
        [
            {
                **row,
                "statements": [
                    query
                    for query in row["statements"]
                    if APPLICATION_TABLE.search(query["sql"])
                ],
            }
            for row in results
        ],
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    run(parser.parse_args().out)


if __name__ == "__main__":
    main()
