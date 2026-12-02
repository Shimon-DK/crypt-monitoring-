"""Linux smoke test: only an owned image and containers, no host bind mounts."""

import json
import os
import secrets
import subprocess
import tarfile
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_support.isolation import LABEL, IsolationError, TemporaryServices, docker

ROOT = Path(__file__).resolve().parents[1]
SECRET_MARKER = b"CRYPT11_SYNTHETIC_SECRET_DO_NOT_COPY"
SECRET_FILES = (
    ".env",
    ".env.production",
    ".env.docker",
    ".git/config",
    ".venv/secret.py",
    ".agents/secret.py",
    ".codex/auth.json",
    "config/.env",
    "config/credentials.json",
    "config/private.key",
    "config/.git/secret.py",
    "crypto/.env",
    "crypto/secret.pem",
    "crypto/management/commands/.env",
    "crypto/__pycache__/secret.py",
    "venv/secret.py",
    "pytest-temp/secret.py",
    "app.log",
    "temporary.tmp",
)


@contextmanager
def build_context():
    # Read only source allowlists, never working .env, Git or runtime directories.
    files = [
        ROOT / name for name in ("Dockerfile", ".dockerignore", "requirements.txt")
    ]
    files.extend(path for path in ROOT.glob("*.py") if not path.name.startswith("."))
    for package in ("config", "crypto"):
        package_root = ROOT / package
        if package_root.is_symlink() or package_root.is_junction():
            raise IsolationError("Ссылки в исходниках build context запрещены.")
        for directory, directories, names in os.walk(package_root, followlinks=False):
            directories[:] = [
                name
                for name in directories
                if not name.startswith(".")
                and name != "__pycache__"
                and not (Path(directory) / name).is_symlink()
                and not (Path(directory) / name).is_junction()
            ]
            files.extend(
                Path(directory) / name
                for name in names
                if name.endswith(".py") and not name.startswith(".")
            )
    with TemporaryDirectory(prefix="crypt11-build-") as directory:
        context = Path(directory)
        for path in files:
            if path.is_symlink() or not path.resolve().is_relative_to(ROOT.resolve()):
                raise IsolationError("Ссылки в исходниках build context запрещены.")
            target = context / path.relative_to(ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
        for name in SECRET_FILES:
            target = context / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(SECRET_MARKER)
        yield context


def verify_build_context(environment, context):
    """Let Docker apply the actual .dockerignore, then inspect everything COPY sees."""
    environment.verify()
    with TemporaryDirectory(prefix="crypt11-context-export-") as directory:
        result = subprocess.run(
            [
                "docker",
                "build",
                "--pull=false",
                "--network=none",
                "--label",
                f"{LABEL}={environment.nonce}",
                "--file",
                "-",
                "--output",
                f"type=local,dest={directory}",
                ".",
            ],
            cwd=context,
            input=b"FROM scratch\nCOPY . /context/\n",
            capture_output=True,
            timeout=60,
            check=False,
        )
        if result.returncode:
            raise IsolationError(
                "Не удалось проверить эффективный Docker build context."
            )
        exported = Path(directory) / "context"
        files = [path for path in exported.rglob("*") if path.is_file()]
        expected = {
            path.relative_to(context).as_posix()
            for path in context.rglob("*")
            if path.is_file()
            and path.relative_to(context).as_posix()
            not in {*SECRET_FILES, ".dockerignore"}
        }
        if {path.relative_to(exported).as_posix() for path in files} != expected or any(
            SECRET_MARKER in path.read_bytes() for path in files
        ):
            raise IsolationError(
                "Docker build context содержит посторонние файлы или неполон."
            )


def _contains_secret_marker(stream):
    tail = b""
    while chunk := stream.read(1024 * 1024):
        if SECRET_MARKER in tail + chunk:
            return True
        tail = (tail + chunk)[-len(SECRET_MARKER) + 1 :]
    return False


def verify_image(environment, image_id):
    """Inspect metadata and every layer, including files removed in later layers."""
    inspected = json.loads(docker("image", "inspect", image_id))[0]
    environment.verify_owner(inspected["Config"])
    if inspected["Id"] != image_id:
        raise IsolationError("Проверка чужого образа запрещена.")
    secret_paths = {"app/" + path for path in SECRET_FILES}
    with TemporaryDirectory(prefix="crypt11-image-") as directory:
        saved = Path(directory) / "image.tar"
        docker("image", "save", "--output", str(saved), image_id)
        with tarfile.open(saved) as archive:
            manifest = archive.extractfile("manifest.json")
            assert manifest is not None
            with manifest:
                entries = json.load(manifest)
            for entry in entries:
                config = archive.extractfile(entry["Config"])
                assert config is not None
                with config:
                    if _contains_secret_marker(config):
                        raise IsolationError(
                            "В метаданные образа попал синтетический секрет."
                        )
                for name in entry["Layers"]:
                    stream = archive.extractfile(name)
                    assert stream is not None
                    with stream, tarfile.open(fileobj=stream, mode="r|*") as layer:
                        for member in layer:
                            if not member.isfile():
                                continue
                            content = layer.extractfile(member)
                            assert content is not None
                            with content:
                                if member.name.removeprefix(
                                    "./"
                                ) in secret_paths or _contains_secret_marker(content):
                                    raise IsolationError(
                                        "В слой образа попал синтетический секрет."
                                    )
    return True


def verify_application(environment, container_id, image_id, image_config):
    environment.verify()
    data = environment.inspect_container(container_id)
    environment.verify_owner(data["Config"])
    if (
        data["Id"] != container_id
        or data["Image"] != image_id
        or not data["State"]["Running"]
        or data["Config"]["User"] != "app"
        or data["Config"]["Cmd"] != image_config["Cmd"]
        or data["Config"].get("Entrypoint") != image_config.get("Entrypoint")
        or data["HostConfig"]["Privileged"]
        or not data["HostConfig"]["ReadonlyRootfs"]
        or data["HostConfig"].get("PortBindings")
        or any(
            mount["Type"] != "tmpfs" or mount["Destination"] != "/tmp"
            for mount in data["Mounts"]
        )
        or [item["NetworkID"] for item in data["NetworkSettings"]["Networks"].values()]
        != [environment.network_id]
    ):
        raise IsolationError("Изоляция контейнера Gunicorn не подтверждена.")


def remove_application(environment, container_id):
    data = environment.inspect_container(container_id)
    environment.verify_owner(data["Config"])
    if data["Id"] != container_id:
        raise IsolationError("Удаление чужого контейнера Gunicorn запрещено.")
    docker("rm", "-f", "-v", container_id)


@contextmanager
def gunicorn_application(environment, database):
    if not environment.internal:
        raise IsolationError("Gunicorn smoke test требует внутреннюю сеть Docker.")
    environment.verify()
    image = "crypt11-smoke:" + environment.nonce
    container_id = None
    image_id = None
    try:
        with build_context() as context:
            verify_build_context(environment, context)
            result = subprocess.run(
                [
                    "docker",
                    "build",
                    "--pull=false",
                    "--label",
                    f"{LABEL}={environment.nonce}",
                    "--tag",
                    image,
                    ".",
                ],
                cwd=context,
                capture_output=True,
                timeout=600,
                check=False,
            )
        if result.returncode:
            # Do not print Docker diagnostics (client proxy settings may be secret).
            log = result.stderr.decode("utf-8", errors="replace")
            causes = "; ".join(
                line.split("fatal error:", 1)[1].strip()
                for line in log.splitlines()
                if "fatal error:" in line
            )
            raise IsolationError("Не удалось собрать образ Gunicorn. " + causes[:300])
        inspected = json.loads(docker("image", "inspect", image))[0]
        environment.verify_owner(inspected["Config"])
        image_id = inspected["Id"]
        values = {
            "DJANGO_SETTINGS_MODULE": "config.settings",
            "DJANGO_SECRET_KEY": secrets.token_urlsafe(32),
            "DJANGO_DEBUG": "False",
            "EXCHANGE_PROVIDER": "coingecko",
            "POSTGRES_USER": "postgres",
            "POSTGRES_PASSWORD": environment.password,
        }
        # Container addresses come only from verified services on the internal network.
        for service, variable in (("postgres", "POSTGRES_HOST"), ("redis", "redis")):
            data = environment.inspect_container(environment.containers[service])
            address = next(iter(data["NetworkSettings"]["Networks"].values()))[
                "IPAddress"
            ]
            if service == "postgres":
                values[variable] = address
            else:
                for key, number in (
                    ("CELERY_BROKER_URL", 0),
                    ("CELERY_RESULT_BACKEND", 1),
                    ("CELERY_SNAPSHOT_LOCK_URL", 2),
                    ("DJANGO_THROTTLE_CACHE_URL", 3),
                    ("DJANGO_ANALYTICS_CACHE_URL", 4),
                ):
                    values[key] = (
                        f"redis://:{environment.password}@{address}:6379/{number}"
                    )
        values.update(POSTGRES_PORT="5432", POSTGRES_DB=database)
        # Do not inherit provider keys, .env, proxy configuration or working endpoints.
        with patch.dict(os.environ, values):
            container_id = docker(
                "run",
                "-d",
                "--pull=never",
                "--network",
                environment.network_id,
                "--label",
                f"{LABEL}={environment.nonce}",
                "--read-only",
                "--tmpfs",
                "/tmp:rw,noexec,nosuid,size=64m",
                *[argument for key in values for argument in ("--env", key)],
                image,
            )
        verify_application(environment, container_id, image_id, inspected["Config"])
        # Test database setup is separate from the image's unchanged Gunicorn CMD.
        docker(
            "exec",
            container_id,
            "python",
            "-B",
            "manage.py",
            "migrate",
            "--noinput",
            "--verbosity",
            "0",
        )
        yield container_id
    finally:
        try:
            if container_id:
                remove_application(environment, container_id)
        finally:
            if image_id:
                inspected = json.loads(docker("image", "inspect", image))[0]
                environment.verify_owner(inspected["Config"])
                if inspected["Id"] != image_id:
                    raise IsolationError("Удаление чужого образа запрещено.")
                docker("image", "rm", image)


def production_report():
    environment = TemporaryServices(internal=True)
    try:
        environment.start()
        with gunicorn_application(environment, environment.database) as container_id:
            script = (ROOT / "test_support" / "production_probe.py").read_text("utf-8")
            report = json.loads(
                docker("exec", container_id, "python", "-B", "-c", script)
            )
            data = environment.inspect_container(container_id)
            environment.verify_owner(data["Config"])
            if data["Id"] != container_id:
                raise IsolationError("Чтение логов чужого контейнера запрещено.")
            # docker() returns stdout only; inspect both streams without printing them.
            logs = subprocess.run(
                ["docker", "logs", container_id],
                capture_output=True,
                timeout=15,
                check=False,
            )
            if logs.returncode:
                raise IsolationError("Не удалось прочитать логи Gunicorn.")
            # Preserve CR/LF bytes: text mode would normalize injected newlines.
            stdout = logs.stdout.decode("utf-8")
            stderr = logs.stderr.decode("utf-8")
            probe = report.pop("access_log_probe")
            report["access_log_fields"] = (
                probe["success"] and probe["line"] in stdout.splitlines()
            )
            report["access_log_safe"] = all(
                secret not in stdout and secret not in stderr
                for secret in probe["secrets"]
            )
            report["access_log_controls"] = {
                name: {
                    "status": case["status"],
                    "exact_line": stdout.split("\n").count(case["line"]) == 1,
                    "single_line": sum(
                        case["marker"] + "/" in line for line in stdout.splitlines()
                    )
                    == 1,
                    "stderr_safe": case["marker"] not in stderr,
                }
                for name, case in probe["controls"].items()
            }
            report["access_log_no_forged_lines"] = not any(
                line.startswith("FORGED")
                for stream in (stdout, stderr)
                for line in stream.splitlines()
            )
            report["command"] = data["Config"]["Cmd"]
            report["image_safe"] = verify_image(environment, data["Image"])
            return report
    finally:
        environment.close()
