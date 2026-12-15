"""Конфигурация только для master-процесса web в Compose."""

import os
import sys
from pathlib import Path


def on_starting(server):
    if sys.platform == "win32":
        raise RuntimeError("Конфигурация Gunicorn предназначена для Linux")
    # Gunicorn читает этот файл по пути, без импорта Django и config.celery.
    if "prometheus_client" in sys.modules:
        raise RuntimeError("Prometheus импортирован до настройки Gunicorn")
    directory = Path("/tmp/prometheus-web")
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_uid != os.getuid():
        raise RuntimeError("Недопустимый каталог метрик Gunicorn")
    for metric_file in directory.glob("*.db"):
        metric_file.unlink()
    os.environ["PROMETHEUS_MULTIPROC_DIR"] = str(directory)
    os.environ["PROMETHEUS_ENABLED"] = "true"


def child_exit(server, worker):
    from prometheus_client import multiprocess

    multiprocess.mark_process_dead(worker.pid)
