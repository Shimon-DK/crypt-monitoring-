"""Отдельный тестовый worker с проверкой временной среды до загрузки Django."""

import json
import os
import re
import subprocess
import sys
import traceback
from contextlib import ExitStack, contextmanager
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from types import SimpleNamespace
from typing import TextIO, cast
from unittest.mock import patch

from test_support import isolation
from test_support.process_tree import process_tree

ROOT = Path(__file__).resolve().parents[1]
PROOF_FIELDS = {
    "nonce",
    "password",
    "database",
    "network_id",
    "containers",
    "ports",
}


def require(condition):
    if not condition:
        raise isolation.IsolationError("Среда дочернего worker не подтверждена.")


def verified_services(configuration):
    require(isinstance(configuration, dict))
    require(set(configuration) == {"proof", "database", "queue", "lock_key"})
    proof = configuration["proof"]
    require(isinstance(proof, dict) and set(proof) == PROOF_FIELDS)
    require(set(proof["containers"]) == {"postgres", "redis"})
    require(set(proof["ports"]) == {"postgres", "redis"})
    require(re.fullmatch(r"[0-9a-f]{32}", proof["nonce"]))
    require(re.fullmatch(r"[0-9a-f]{64}", proof["network_id"]))
    for container_id in proof["containers"].values():
        require(re.fullmatch(r"[0-9a-f]{64}", container_id))
    for port in proof["ports"].values():
        require(type(port) is int and 0 < port < 65536)
    require(re.fullmatch(r"crypt9-lock-[0-9a-f]{32}", configuration["queue"]))
    require(re.fullmatch(r"crypt9-lock-test:[0-9a-f]{32}", configuration["lock_key"]))

    services = isolation.TemporaryServices()
    require(proof["database"] == services.database)
    require(configuration["database"] == "test_" + services.database)
    for name, value in proof.items():
        setattr(services, name, value)

    context = json.loads(isolation.docker("context", "inspect"))[0]
    for endpoint in (
        context["Endpoints"]["docker"]["Host"],
        os.environ.get("DOCKER_HOST"),
    ):
        require(not endpoint or endpoint.startswith(("npipe:////./pipe/", "unix:///")))
    services.verify()
    for service, container_id in services.containers.items():
        data = json.loads(isolation.docker("inspect", container_id))[0]
        values = dict(item.split("=", 1) for item in data["Config"]["Env"])
        password_name = (
            "POSTGRES_PASSWORD" if service == "postgres" else "CRYPT9_REDIS_PASSWORD"
        )
        require(values.get(password_name) == services.password)
        if service == "postgres":
            require(values.get("POSTGRES_DB") == services.database)
    return services


def run_worker(configuration):
    services = verified_services(configuration)
    values = services.environment()
    values["POSTGRES_DB"] = configuration["database"]
    counters = {"provider_calls": 0, "http_calls": 0}

    def reject_http(*args, **kwargs):
        counters["http_calls"] += 1
        raise AssertionError("Внешние HTTP-запросы в дочернем worker запрещены")

    def reject_provider(*args, **kwargs):
        counters["provider_calls"] += 1
        raise AssertionError("Занятая блокировка должна исключать вызов провайдера")

    with (
        patch.object(isolation, "_active_environment", services),
        patch.dict(os.environ, values),
        patch("dotenv.load_dotenv", return_value=False),
        isolation.guard_connections(),
        patch("requests.sessions.Session.request", reject_http),
    ):
        import django

        django.setup()
        services.validate_settings()

        from celery import Celery
        from celery.contrib.testing.worker import start_worker
        from django.conf import settings
        from django.db import connections

        from crypto import snapshot_lock
        from crypto.tasks import collect_snapshot

        app = Celery(
            "lock-process",
            broker=services.redis_url(0),
            backend=services.redis_url(1),
            set_as_current=False,
        )
        app.conf.update(
            accept_content=["json"],
            task_serializer="json",
            result_serializer="json",
            worker_hijack_root_logger=False,
            worker_enable_remote_control=False,
        )
        require(collect_snapshot.name in app.tasks)
        try:
            with (
                patch.object(
                    settings, "CELERY_SNAPSHOT_LOCK_URL", services.redis_url(0)
                ),
                patch.object(snapshot_lock, "LOCK_KEY", configuration["lock_key"]),
                patch("providers.CoinGeckoProvider._get_assets", reject_provider),
                patch("providers.CoinMarketCapProvider._get_assets", reject_provider),
                start_worker(
                    app,
                    pool="solo",
                    concurrency=1,
                    queues=[configuration["queue"]],
                    hostname=configuration["queue"],
                    perform_ping_check=False,
                    loglevel="CRITICAL",
                    shutdown_timeout=15,
                ),
            ):
                print(json.dumps({"ready": True, "pid": os.getpid()}), flush=True)
                require(sys.stdin.readline().strip() in {"stop", ""})
        finally:
            connections.close_all()
            app.close()
    print(json.dumps({"stopped": True, **counters}), flush=True)


def child_environment():
    # Переносим только настройки ОС и Docker, без рабочего окружения приложения.
    allowed = {
        "SYSTEMROOT",
        "WINDIR",
        "PATH",
        "TEMP",
        "TMP",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "LOCALAPPDATA",
        "APPDATA",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_CONFIG",
    }
    values = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    values.update(PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    if os.name == "nt":
        values["__PYVENV_LAUNCHER__"] = sys.executable
    return values


def read_messages(stream, messages):
    try:
        while line := stream.readline(4097):
            if len(line) > 4096:
                break
            try:
                messages.put(json.loads(line))
            except ValueError:
                break
    finally:
        messages.put(None)


def stop_process(process, timeout, tree):
    forced = False
    try:
        try:
            process.stdin.write("stop\n")
            process.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                process.stdin.close()
            except (BrokenPipeError, OSError):
                pass
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            forced = True
            tree.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                tree.kill()
                process.wait(timeout=5)
    finally:
        if process.poll() is None:
            tree.kill()
            process.wait(timeout=5)
    return forced


def close_output(process, reader):
    if reader is not None and reader.ident is not None:
        reader.join(timeout=5)
        require(not reader.is_alive())
    if process is not None:
        process.stdout.close()


@contextmanager
def worker_process(
    services,
    *,
    database,
    queue,
    lock_key,
    startup_timeout=30,
    shutdown_timeout=20,
):
    """Передает конфигурацию через pipe и завершает собственное дерево процессов."""
    configuration = {
        "proof": {name: getattr(services, name) for name in PROOF_FIELDS},
        "database": database,
        "queue": queue,
        "lock_key": lock_key,
    }
    # Обходим Windows redirector, сохраняя окружение .venv и управляемый PID.
    # Приватный путь CPython не объявлен в typeshed.
    executable = getattr(sys, "_base_executable") if os.name == "nt" else sys.executable
    tree = process_tree()
    process = reader = None
    try:
        process = subprocess.Popen(
            [executable, "-B", "-m", "test_support.worker_process"],
            cwd=ROOT,
            env=child_environment(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            **tree.popen_options,
        )
        state = SimpleNamespace(process=process, pid=process.pid, forced=False)
        # Без конфигурации worker еще не может запустить Docker CLI.
        tree.attach(process)
        messages: Queue[object] = Queue()
        reader = Thread(
            target=read_messages,
            args=(process.stdout, messages),
            daemon=True,
            name="crypt9-worker-output-" + str(process.pid),
        )
        reader.start()
        # stdin=PIPE и text=True гарантируют текстовый поток.
        cast(TextIO, process.stdin).write(json.dumps(configuration) + "\n")
        cast(TextIO, process.stdin).flush()
        try:
            ready = messages.get(timeout=startup_timeout)
        except Empty:
            raise RuntimeError("Дочерний worker не подтвердил готовность") from None
        if isinstance(ready, dict) and "error_type" in ready:
            raise RuntimeError(
                "Запуск дочернего worker отклонен: "
                + ready["error_type"]
                + " ("
                + ", ".join(ready["locations"])
                + ")"
            )
        require(ready == {"ready": True, "pid": process.pid})
        yield state
    finally:
        with ExitStack() as cleanup:
            cleanup.callback(close_output, process, reader)
            if process is not None:
                cleanup.callback(process.wait, timeout=5)
            cleanup.callback(tree.close)
            if process is not None:
                if tree.assigned:
                    state.forced = stop_process(process, shutdown_timeout, tree)
                else:
                    process.kill()
                    cast(TextIO, process.stdin).close()
    require(not state.forced and process.returncode == 0)
    require(
        messages.get(timeout=1)
        == {
            "stopped": True,
            "provider_calls": 0,
            "http_calls": 0,
        }
    )


def main():
    try:
        line = sys.stdin.readline(16385)
        require(len(line) <= 16384)
        run_worker(json.loads(line))
    except Exception as exc:
        # Не раскрываем содержимое конфигурации и исключений с учетными данными.
        frames = traceback.extract_tb(exc.__traceback__)[-3:]
        print(
            json.dumps(
                {
                    "error": "Запуск дочернего worker запрещен",
                    "error_type": type(exc).__name__,
                    "locations": [
                        Path(frame.filename).name + ":" + str(frame.lineno)
                        for frame in frames
                    ],
                }
            ),
            flush=True,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
