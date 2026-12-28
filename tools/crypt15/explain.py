"""Прогрев и пять EXPLAIN-повторов в восстановленной копии CRYPT-15."""

import argparse
import json
import os
import re
from pathlib import Path

from tools.crypt15.artifacts import (
    MARKET_TABLES,
    TRADE_TABLES,
    decode_param,
    sequence_state,
    table_state,
    write_json,
)
from tools.crypt15.guard import require_owned

PHASES = ("reads", "buy", "partial", "full")
EXPLAIN = "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "


def restore_sequences(connection, baseline):
    observed = sequence_state(connection)
    if observed.keys() != baseline.keys():
        raise RuntimeError("Набор последовательностей изменился.")
    with connection.cursor() as cursor:
        for name, state in baseline.items():
            if observed[name] != state:
                quoted = connection.ops.quote_name(name)
                cursor.execute(
                    "SELECT setval(%s::regclass, %s, %s)", [f"public.{quoted}", *state]
                )
    if sequence_state(connection) != baseline:
        raise RuntimeError("Не удалось восстановить последовательности.")


def run(artifacts, phase, output):
    os.environ["DJANGO_SETTINGS_MODULE"] = "tools.crypt15.settings"
    import django
    from django.db import connection, transaction

    django.setup()
    require_owned(connection, "clone")
    all_requests = json.loads(
        (artifacts / "application-sql.json").read_text(encoding="utf-8")
    )
    requests = [row for row in all_requests if row["phase"] == phase]
    if not requests or not all(row["statements"] for row in requests):
        raise ValueError(f"В артефакте отсутствует SQL для {phase}.")
    if output.exists():
        raise FileExistsError("Файл планов уже существует.")
    expected_state = json.loads(
        (artifacts / "source-state.json").read_text(encoding="utf-8")
    )[phase]
    expected_sequences = expected_state["sequences"]
    lock_id = 1503002
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [lock_id])
        if not cursor.fetchone()[0]:
            raise RuntimeError("Копия уже используется для EXPLAIN.")
    try:
        if sequence_state(connection) != expected_sequences:
            raise RuntimeError("Последовательности копии не совпадают со снимком фазы.")
        if (
            table_state(connection, MARKET_TABLES + TRADE_TABLES)
            != expected_state["tables"]
        ):
            raise RuntimeError("Данные копии не совпадают со снимком фазы.")
        expected_trade_state = {
            name: expected_state["tables"][name] for name in TRADE_TABLES
        }
        runs = []
        for repeat in range(6):
            batch = []
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        if phase == "reads":
                            cursor.execute("SET TRANSACTION READ ONLY")
                        for row in requests:
                            plans = []
                            for statement in row["statements"]:
                                sql = statement["sql"]
                                allowed = (
                                    r"^\s*SELECT\b"
                                    if phase == "reads"
                                    else (r"^\s*(?:SELECT|INSERT|UPDATE|DELETE)\b")
                                )
                                if statement["many"] or not re.match(
                                    allowed, sql, re.IGNORECASE
                                ):
                                    raise ValueError(
                                        "Неподдерживаемый SQL в артефакте."
                                    )
                                cursor.execute(
                                    EXPLAIN + sql, decode_param(statement["params"])
                                )
                                plans.append(
                                    {
                                        "sql": sql,
                                        "params": statement["params"],
                                        "plan": cursor.fetchone()[0],
                                    }
                                )
                            batch.append(
                                {
                                    "label": row["label"],
                                    "path": row["path"],
                                    "plans": plans,
                                }
                            )
                    transaction.set_rollback(True)
            finally:
                if phase != "reads":
                    restore_sequences(connection, expected_sequences)
                    if table_state(connection, TRADE_TABLES) != expected_trade_state:
                        raise RuntimeError(
                            "Данные после отката не совпадают с исходными."
                        )
            if repeat:
                runs.append({"repeat": repeat, "requests": batch})
        write_json(output, {"phase": phase, "warmups": 1, "runs": runs})
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [lock_id])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--phase", choices=PHASES, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    run(args.artifacts, args.phase, args.out)


if __name__ == "__main__":
    main()
