"""Проверяет изоляцию и завершение отдельного тестового worker."""

import copy
import json
import os
import subprocess
import sys
import threading
import time
from queue import Empty, Queue
from unittest.mock import Mock
from uuid import uuid4

import django
import dotenv
import psycopg2
import pytest

from test_support import isolation
from test_support import process_tree as tree_module
from test_support import worker_process as worker_module


def wait_until(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "Истек срок ожидания процесса"
        time.sleep(0.01)


class Descendant:
    def __init__(self, pid):
        self.pid = pid
        self.handle = None
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            signatures = {
                "OpenProcess": (
                    [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD],
                    wintypes.HANDLE,
                ),
                "WaitForSingleObject": (
                    [wintypes.HANDLE, wintypes.DWORD],
                    wintypes.DWORD,
                ),
                "TerminateProcess": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
                "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
            }
            for name, (arguments, result) in signatures.items():
                function = getattr(self.kernel, name)
                function.argtypes, function.restype = arguments, result
            self.handle = self.kernel.OpenProcess(0x100000 | 0x1000 | 1, False, pid)
            assert self.handle, "Не удалось получить собственный процесс"

    def alive(self):
        if sys.platform == "win32" and self.handle is not None:
            return self.kernel.WaitForSingleObject(self.handle, 0) == 258
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            return False
        return True

    def close(self):
        try:
            if self.alive():
                if sys.platform == "win32" and self.handle is not None:
                    assert self.kernel.TerminateProcess(self.handle, 1)
                else:
                    import signal

                    os.kill(self.pid, getattr(signal, "SIGKILL"))
                wait_until(lambda: not self.alive())
        finally:
            if sys.platform == "win32" and self.handle is not None:
                assert self.kernel.CloseHandle(self.handle)


@pytest.fixture
def configuration():
    services = isolation.TemporaryServices()
    services.network_id = "a" * 64
    services.containers = {"postgres": "b" * 64, "redis": "c" * 64}
    services.ports = {"postgres": 15432, "redis": 16379}
    return {
        "proof": {name: getattr(services, name) for name in worker_module.PROOF_FIELDS},
        "database": "test_" + services.database,
        "queue": "crypt9-lock-" + uuid4().hex,
        "lock_key": "crypt9-lock-test:" + uuid4().hex,
    }


@pytest.fixture
def docker_metadata(monkeypatch, configuration):
    proof = configuration["proof"]
    network = {
        "Id": proof["network_id"],
        "Driver": "bridge",
        "Labels": {isolation.LABEL: proof["nonce"]},
    }
    containers = {}
    for service, identifier in proof["containers"].items():
        port = "5432/tcp" if service == "postgres" else "6379/tcp"
        password_name = (
            "POSTGRES_PASSWORD" if service == "postgres" else "CRYPT9_REDIS_PASSWORD"
        )
        containers[identifier] = {
            "Id": identifier,
            "State": {"Running": True},
            "Mounts": [],
            "Config": {
                "Labels": {isolation.LABEL: proof["nonce"]},
                "Env": [
                    password_name + "=" + proof["password"],
                    "POSTGRES_DB=" + proof["database"],
                ],
            },
            "HostConfig": {"Privileged": False, "PortBindings": {port: [{}]}},
            "NetworkSettings": {
                "Networks": {"test": {"NetworkID": proof["network_id"]}},
                "Ports": {
                    port: [
                        {
                            "HostIp": "127.0.0.1",
                            "HostPort": str(proof["ports"][service]),
                        }
                    ]
                },
            },
        }

    def inspect(*arguments):
        if arguments == ("context", "inspect"):
            value = {"Endpoints": {"docker": {"Host": "unix:///test-docker.sock"}}}
        elif arguments == ("network", "inspect", proof["network_id"]):
            value = network
        else:
            assert arguments[0] == "inspect"
            value = containers[arguments[1]]
        return json.dumps([value])

    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(isolation, "docker", Mock(side_effect=inspect))


@pytest.mark.parametrize(
    "fault",
    [
        "proof",
        "database",
        "postgres",
        "redis",
        "password",
        "owner",
        "daemon",
        "lock_key",
    ],
)
def test_unconfirmed_child_environment_is_rejected_before_django(
    configuration,
    docker_metadata,
    monkeypatch,
    fault,
):
    changed = copy.deepcopy(configuration)
    if fault == "proof":
        changed.pop("proof")
    elif fault == "database":
        changed["database"] = configuration["proof"]["database"]
    elif fault in {"postgres", "redis"}:
        changed["proof"]["ports"][fault] = 5432 if fault == "postgres" else 6379
    elif fault == "password":
        changed["proof"]["password"] = "неподтвержденный-пароль"
    elif fault == "owner":
        changed["proof"]["nonce"] = uuid4().hex
    elif fault == "daemon":
        monkeypatch.setenv("DOCKER_HOST", "tcp://example.com:2376")
    else:
        changed["lock_key"] = "crypt-monitoring:snapshot:collection-lock"
    setup, connect = Mock(), Mock()
    monkeypatch.setattr(django, "setup", setup)
    monkeypatch.setattr(psycopg2, "connect", connect)

    with pytest.raises(isolation.IsolationError):
        worker_module.run_worker(changed)

    setup.assert_not_called()
    connect.assert_not_called()


def test_child_installs_guards_before_django_setup(
    configuration,
    docker_metadata,
    monkeypatch,
):
    import socket

    import requests

    connect, network, load_dotenv = Mock(), Mock(), Mock()
    monkeypatch.setattr(psycopg2, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect", network)
    monkeypatch.setattr(dotenv, "load_dotenv", load_dotenv)

    class SetupReached(Exception):
        pass

    def checked_setup():
        assert isolation.require_environment().nonce == configuration["proof"]["nonce"]
        assert os.environ["POSTGRES_DB"] == configuration["database"]
        assert dotenv.load_dotenv(worker_module.ROOT / ".env") is False
        with pytest.raises(isolation.IsolationError):
            psycopg2.connect(dsn="hostaddr=127.0.0.1 port=5432")
        with socket.socket() as client, pytest.raises(isolation.IsolationError):
            client.connect(("127.0.0.1", 6379))
        with pytest.raises(AssertionError, match="HTTP"):
            requests.get("https://example.com")
        raise SetupReached

    monkeypatch.setattr(django, "setup", checked_setup)
    with pytest.raises(SetupReached):
        worker_module.run_worker(configuration)
    connect.assert_not_called()
    network.assert_not_called()
    load_dotenv.assert_not_called()


def test_child_environment_does_not_inherit_application_secrets(monkeypatch):
    for key in ("POSTGRES_PASSWORD", "CELERY_BROKER_URL", "COINMARKETCAP_API_KEY"):
        monkeypatch.setenv(key, "не-для-дочернего-процесса")
    values = worker_module.child_environment()
    assert "POSTGRES_PASSWORD" not in values
    assert "CELERY_BROKER_URL" not in values
    assert "COINMARKETCAP_API_KEY" not in values


def test_actual_child_rejects_missing_proof_without_secret_output():
    result = subprocess.run(
        [sys.executable, "-B", "-m", "test_support.worker_process"],
        cwd=worker_module.ROOT,
        env=worker_module.child_environment(),
        input=json.dumps({"password": "не-выводить"}) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    assert result.returncode == 1
    message = json.loads(result.stdout)
    assert message["error"] == "Запуск дочернего worker запрещен"
    assert message["error_type"] == "IsolationError"
    assert message["locations"]
    assert "не-выводить" not in result.stdout + result.stderr


def test_startup_timeout_reaps_child_and_output_thread(configuration, monkeypatch):
    original_popen = subprocess.Popen
    children = []

    def slow_child(arguments, **kwargs):
        process = original_popen(
            [arguments[0], "-B", "-c", "import time; time.sleep(60)"],
            **kwargs,
        )
        children.append(process)
        return process

    monkeypatch.setattr(worker_module.subprocess, "Popen", slow_child)
    services = isolation.TemporaryServices()
    for key, value in configuration["proof"].items():
        setattr(services, key, value)
    with pytest.raises(RuntimeError, match="готовность"):
        with worker_module.worker_process(
            services,
            database=configuration["database"],
            queue=configuration["queue"],
            lock_key=configuration["lock_key"],
            startup_timeout=0.1,
            shutdown_timeout=0.1,
        ):
            pytest.fail("Worker не должен подтвердить готовность")
    assert children[0].poll() is not None
    assert not any(
        thread.name == "crypt9-worker-output-" + str(children[0].pid)
        for thread in threading.enumerate()
    )


def test_process_protocol_controls_actual_interpreter(configuration, monkeypatch):
    original_popen = subprocess.Popen
    script = """
import json
import os
import sys
import celery

json.loads(sys.stdin.readline())
print(json.dumps({'ready': True, 'pid': os.getpid()}), flush=True)
assert sys.stdin.readline().strip() == 'stop'
print(json.dumps({'stopped': True, 'provider_calls': 0, 'http_calls': 0}), flush=True)
"""

    def protocol_child(arguments, **kwargs):
        return original_popen([arguments[0], "-B", "-c", script], **kwargs)

    monkeypatch.setattr(worker_module.subprocess, "Popen", protocol_child)
    services = isolation.TemporaryServices()
    for key, value in configuration["proof"].items():
        setattr(services, key, value)
    with worker_module.worker_process(
        services,
        database=configuration["database"],
        queue=configuration["queue"],
        lock_key=configuration["lock_key"],
    ) as child:
        assert child.pid == child.process.pid
        assert child.pid != os.getpid()
        assert child.process.poll() is None
    assert child.process.returncode == 0
    assert not child.forced


@pytest.mark.parametrize(
    "mode",
    ["timeout", "normal", "body_error", "early_exit", "inherited_output", "tree_error"],
)
def test_worker_cleanup_stops_nested_process(
    configuration,
    monkeypatch,
    tmp_path,
    mode,
):
    pid_file = tmp_path / "descendant.pid"
    script = """
import json
import os
import subprocess
import sys
from pathlib import Path

json.loads(sys.stdin.readline())
descendant = subprocess.Popen(
    [sys.executable, '-B', '-c', 'import time; time.sleep(60)'],
    stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    stdout=None if sys.argv[2] == 'inherited_output' else subprocess.DEVNULL,
)
Path(sys.argv[1]).write_text(str(descendant.pid))
if sys.argv[2] in {'timeout', 'tree_error'}:
    descendant.wait()
elif sys.argv[2] == 'early_exit':
    raise SystemExit(7)
else:
    print(json.dumps({'ready': True, 'pid': os.getpid()}), flush=True)
    assert sys.stdin.readline().strip() == 'stop'
    print(json.dumps({'stopped': True, 'provider_calls': 0, 'http_calls': 0}),
          flush=True)
"""
    original_popen = subprocess.Popen
    children = []
    descendants: list[Descendant] = []
    executable = getattr(sys, "_base_executable") if os.name == "nt" else sys.executable
    unrelated = original_popen(
        [executable, "-B", "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=worker_module.child_environment(),
    )

    def nested_child(arguments, **kwargs):
        process = original_popen(
            [arguments[0], "-B", "-c", script, str(pid_file), mode],
            **kwargs,
        )
        children.append(process)
        return process

    class ProcessWitnessQueue(Queue[object]):
        def get(self, *args, **kwargs):
            if not descendants:
                wait_until(lambda: pid_file.exists() and pid_file.stat().st_size)
                descendants.append(Descendant(int(pid_file.read_text())))
            if mode in {"timeout", "tree_error"}:
                raise Empty
            return super().get(*args, **kwargs)

    monkeypatch.setattr(worker_module.subprocess, "Popen", nested_child)
    monkeypatch.setattr(worker_module, "Queue", ProcessWitnessQueue)
    if mode == "tree_error":
        factory = worker_module.process_tree

        def failing_tree():
            tree = factory()
            tree.terminate = Mock(side_effect=OSError("Ошибка завершения дерева"))
            return tree

        monkeypatch.setattr(worker_module, "process_tree", failing_tree)
    services = isolation.TemporaryServices()
    for key, value in configuration["proof"].items():
        setattr(services, key, value)
    try:

        def run():
            with worker_module.worker_process(
                services,
                database=configuration["database"],
                queue=configuration["queue"],
                lock_key=configuration["lock_key"],
                startup_timeout=10,
                shutdown_timeout=0.1 if mode in {"timeout", "tree_error"} else 10,
            ):
                assert descendants[0].alive()
                if mode == "body_error":
                    raise ValueError("Ошибка внутри проверки")

        if mode == "timeout":
            with pytest.raises(RuntimeError, match="готовность"):
                run()
        elif mode == "early_exit":
            with pytest.raises(isolation.IsolationError):
                run()
        elif mode == "body_error":
            with pytest.raises(ValueError, match="внутри проверки"):
                run()
        elif mode == "tree_error":
            with pytest.raises(OSError, match="Ошибка завершения дерева"):
                run()
        else:
            run()
        assert children[0].poll() is not None
        wait_until(lambda: not descendants[0].alive(), timeout=2)
        assert unrelated.poll() is None, "Завершен посторонний контрольный процесс"
        assert not any(
            thread.name == "crypt9-worker-output-" + str(children[0].pid)
            for thread in threading.enumerate()
        )
    finally:
        try:
            try:
                if not descendants and pid_file.exists():
                    descendants.append(Descendant(int(pid_file.read_text())))
                for descendant in descendants:
                    descendant.close()
            finally:
                for process in children:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=5)
        finally:
            unrelated.kill()
            unrelated.wait(timeout=5)


@pytest.mark.parametrize("failure", ["launch", "attach", "reader"])
def test_bootstrap_exception_closes_tree_and_reaps_worker(
    configuration,
    monkeypatch,
    failure,
):
    factory, original_popen = worker_module.process_tree, subprocess.Popen
    trees, children = [], []

    def create_tree():
        tree = factory()
        trees.append(tree)
        if failure == "attach":
            tree.attach = Mock(side_effect=OSError("Привязка запрещена"))
        return tree

    def create_process(*args, **kwargs):
        if failure == "launch":
            raise OSError("Запуск запрещен")
        process = original_popen(*args, **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(worker_module, "process_tree", create_tree)
    monkeypatch.setattr(worker_module.subprocess, "Popen", create_process)
    if failure == "reader":
        reader = Mock(ident=None)
        reader.start.side_effect = OSError("Поток запрещен")
        monkeypatch.setattr(worker_module, "Thread", Mock(return_value=reader))
    services = isolation.TemporaryServices()
    for key, value in configuration["proof"].items():
        setattr(services, key, value)

    with pytest.raises(OSError, match="запрещен"):
        with worker_module.worker_process(
            services,
            database=configuration["database"],
            queue=configuration["queue"],
            lock_key=configuration["lock_key"],
        ):
            pytest.fail("Запуск не должен завершиться")

    tree = trees[0]
    assert getattr(tree, "_handle", None) is None
    assert getattr(tree, "_group", None) is None
    for process in children:
        assert process.poll() is not None
        assert process.stdin is not None and process.stdout is not None
        assert process.stdin.closed and process.stdout.closed


def test_posix_signals_target_only_new_worker_group(monkeypatch):
    import signal

    send = Mock()
    monkeypatch.setattr(tree_module.os, "getpgid", lambda pid: pid, raising=False)
    monkeypatch.setattr(tree_module.os, "killpg", send, raising=False)
    monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)
    group = tree_module._PosixGroup()
    process = Mock(pid=123456)
    assert group.popen_options == {"start_new_session": True}
    group.attach(process)

    group.terminate()
    group.kill()
    send.assert_any_call(process.pid, signal.SIGTERM)
    send.assert_any_call(process.pid, getattr(signal, "SIGKILL"))
    send.side_effect = ProcessLookupError
    group.close()

    assert group._group is None
    assert all(call.args[0] == process.pid for call in send.call_args_list)


def test_posix_refuses_shared_group_without_signals(monkeypatch):
    send = Mock()
    monkeypatch.setattr(tree_module.os, "getpgid", lambda pid: 1, raising=False)
    monkeypatch.setattr(tree_module.os, "killpg", send, raising=False)
    group = tree_module._PosixGroup()

    with pytest.raises(RuntimeError, match="отдельную группу"):
        group.attach(Mock(pid=123456))
    group.close()

    send.assert_not_called()
    assert not group.assigned


def test_tree_completion_wait_has_a_deadline(monkeypatch):
    monkeypatch.setattr(
        tree_module.time,
        "monotonic",
        Mock(side_effect=[0, 6]),
    )
    with pytest.raises(RuntimeError, match="не завершилось вовремя"):
        tree_module._wait_for(lambda: False, timeout=5)


def test_stop_escalates_from_term_to_kill_for_whole_tree():
    process, tree = Mock(), Mock()
    process.wait.side_effect = [
        subprocess.TimeoutExpired("worker", 0.1),
        subprocess.TimeoutExpired("worker", 5),
        0,
    ]
    process.poll.return_value = 0

    assert worker_module.stop_process(process, 0.1, tree)

    tree.terminate.assert_called_once()
    tree.kill.assert_called_once()
    process.terminate.assert_not_called()
    process.kill.assert_not_called()
    assert process.wait.call_count == 3
