"""Проверяет готовность контейнера без нового HTTP-маршрута и записи данных."""

import os
import socket
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path

import psycopg2
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import connection
from redis import Redis

from config import celery_app


def check_dependencies() -> None:
    parameters = {
        **connection.get_connection_params(),
        "connect_timeout": 2,
        "options": "-c statement_timeout=2000",
    }
    with closing(psycopg2.connect(**parameters)) as database:
        with database.cursor() as cursor:
            cursor.execute("SELECT 1")
            if cursor.fetchone() != (1,):
                raise RuntimeError
    cache_url = settings.CACHES["default"]["LOCATION"]
    if not isinstance(cache_url, str):
        raise RuntimeError
    urls = {
        settings.CELERY_BROKER_URL,
        settings.CELERY_RESULT_BACKEND,
        settings.CELERY_SNAPSHOT_LOCK_URL,
        cache_url,
    }
    for url in urls:
        with closing(
            Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
        ) as client:
            if not client.ping():
                raise RuntimeError


class Command(BaseCommand):
    help = "Проверяет PostgreSQL, Redis и процесс выбранного сервиса."
    requires_system_checks: list[str] = []

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("service", choices=("web", "worker", "beat"))

    def handle(self, *args, **options):
        try:
            check_dependencies()
            service = options["service"]
            if service == "web":
                with closing(HTTPConnection("127.0.0.1", 8000, timeout=3)) as http:
                    http.request(
                        "GET",
                        "/admin/login/",
                        headers={"Host": settings.ALLOWED_HOSTS[0].lstrip(".")},
                    )
                    if http.getresponse().status != 200:
                        raise RuntimeError
            elif service == "worker":
                node = f"worker@{socket.gethostname()}"
                replies = celery_app.control.ping(destination=[node], timeout=3)
                if not replies or not any(
                    reply.get(node, {}).get("ok") == "pong" for reply in replies
                ):
                    raise RuntimeError
            else:
                pid = int(Path("/tmp/celerybeat.pid").read_text().strip())
                if pid <= 1:
                    raise RuntimeError
                os.kill(pid, 0)
                directory = Path("/var/lib/celery")
                if not os.access(directory, os.W_OK) or not any(
                    path.is_file() for path in directory.glob("celerybeat-schedule*")
                ):
                    raise RuntimeError
        except Exception:
            # Исключения клиентов могут содержать адреса, пароли и детали БД.
            raise CommandError("Сервис или его зависимости не готовы.") from None
