"""Проверки настроек Gunicorn без запуска HTTP-сервера, Django и Docker."""

import json
import os
import shlex
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest


def image_gunicorn_configuration():
    dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text(
        encoding="utf-8"
    )
    runtime_lines = dockerfile.rsplit("\nFROM ", 1)[-1].splitlines()
    arguments = next(
        line.removeprefix("ENV GUNICORN_CMD_ARGS=")
        for line in runtime_lines
        if line.startswith("ENV GUNICORN_CMD_ARGS=")
    )
    command = json.loads(
        next(
            line.removeprefix("CMD ")
            for line in runtime_lines
            if line.startswith("CMD ")
        )
    )
    return arguments, command


def test_image_disables_gunicorn_control_socket():
    arguments, command = image_gunicorn_configuration()
    assert shlex.split(arguments) == ["--no-control-socket"]
    assert command[:2] == ["gunicorn", "config.wsgi:application"]


@pytest.mark.skipif(sys.platform == "win32", reason="Gunicorn требует POSIX.")
def test_gunicorn_env_disables_control_server_and_preserves_http():
    from gunicorn.app.wsgiapp import WSGIApplication  # type: ignore[import-untyped]
    from gunicorn.arbiter import Arbiter  # type: ignore[import-untyped]

    arguments, command = image_gunicorn_configuration()
    with (
        patch.dict(os.environ, {"GUNICORN_CMD_ARGS": arguments}, clear=True),
        patch.object(sys, "argv", command),
    ):
        application = WSGIApplication()
    assert application.cfg.control_socket_disable is True
    assert application.cfg.bind == ["0.0.0.0:8000"]
    assert application.cfg.workers == 2
    assert application.cfg.settings["logger_class"].value == (
        "config.gunicorn_logging.SafeAccessLogger"
    )
    assert application.cfg.accesslog == "-"
    assert application.cfg.access_log_format == "%(m)s %(U)s %(s)s %(B)s"

    # Не запускаем сервер: проверяем, что создание control socket пропущено.
    arbiter = object.__new__(Arbiter)
    arbiter.cfg = application.cfg
    arbiter.log = Mock()
    arbiter._control_server = None
    with patch("gunicorn.ctl.server.ControlSocketServer") as control_server:
        arbiter._start_control_server()
    control_server.assert_not_called()
    assert arbiter._control_server is None
