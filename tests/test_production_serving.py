import json
import runpy
import shutil
import tarfile
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest

from test_support import production
from test_support.isolation import LABEL, IsolationError, TemporaryServices
from test_support.production import (
    SECRET_FILES,
    SECRET_MARKER,
    build_context,
    gunicorn_application,
    production_report,
    remove_application,
    verify_application,
    verify_build_context,
    verify_image,
)


@pytest.fixture(scope="module")
def serving_report(isolated_services):
    return production_report()


@pytest.mark.parametrize("debug", [True, False])
def test_static_configuration(settings_environment, monkeypatch, debug):
    monkeypatch.setenv("DJANGO_DEBUG", str(debug))
    configured = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "config/settings.py")
    )
    assert configured["MIDDLEWARE"][:2] == [
        "django.middleware.security.SecurityMiddleware",
        "whitenoise.middleware.WhiteNoiseMiddleware",
    ]
    assert (
        configured["STORAGES"]["default"]["BACKEND"]
        == "django.core.files.storage.FileSystemStorage"
    )
    assert configured["STORAGES"]["staticfiles"]["BACKEND"] == (
        "django.contrib.staticfiles.storage.StaticFilesStorage"
        if debug
        else "whitenoise.storage.CompressedManifestStaticFilesStorage"
    )
    assert configured["STATIC_ROOT"] == configured["BASE_DIR"] / "staticfiles"


def test_gunicorn_linux_with_production_settings(serving_report):
    assert serving_report["linux"] and serving_report["gunicorn"]
    assert serving_report["workers"] == 2
    assert serving_report["debug"] is False
    assert (
        serving_report["storage"]
        == "whitenoise.storage.CompressedManifestStaticFilesStorage"
    )
    assert serving_report["safe_404"]
    assert serving_report["django_redis_version"] == "7.0.0"
    assert serving_report["cache_databases"] == {"default": "/3", "analytics": "/4"}


def test_real_http_api_and_swagger(serving_report):
    for check in ("root", "snapshots", "docs", "schema", "local_assets"):
        assert serving_report[check], check


def test_two_gunicorn_workers_share_sequential_anonymous_quota(serving_report):
    report = serving_report["shared_throttling"]
    assert report["master_pid"] == 1 and report["ip"] == "127.0.0.1"
    assert len(set(report["worker_pids"])) == 2
    rows = report["requests"]
    assert [row["status"] for row in rows] == [200, 200, 200, 200, 200, 429]
    assert {row["pid"] for row in rows} == set(report["worker_pids"])
    assert all(row["pid"] != row["paused_pid"] for row in rows)
    assert rows[0]["pid"] != rows[-1]["pid"]
    print("Gunicorn shared quota:", report)


def test_production_image_contains_no_synthetic_secrets(serving_report):
    assert serving_report["image_safe"] is True


def test_fresh_image_runs_stock_gunicorn_cmd(serving_report):
    assert serving_report["command"] == [
        "gunicorn",
        "config.wsgi:application",
        "--bind",
        "0.0.0.0:8000",
        "--workers",
        "2",
        "--access-logfile",
        "-",
        "--logger-class",
        "config.gunicorn_logging.SafeAccessLogger",
        "--access-logformat",
        "%(m)s %(U)s %(s)s %(B)s",
    ]


def test_stock_cmd_logs_path_and_status_without_url_or_referer_secrets(serving_report):
    assert serving_report["access_log_fields"] is True
    assert serving_report["access_log_safe"] is True


@pytest.mark.parametrize(
    "control",
    [
        "lf",
        "cr",
        "crlf",
        "nul",
        "tab",
        "vertical_tab",
        "form_feed",
        "escape",
        "delete",
        "next_line",
        "line_separator",
        "paragraph_separator",
        "space",
        "backslash",
        "literal_escape",
    ],
)
def test_stock_cmd_escapes_path_controls_without_forging_log_lines(
    serving_report, control
):
    result = serving_report["access_log_controls"][control]
    assert result["status"] == 404
    assert result["exact_line"] is True
    assert result["single_line"] is True
    assert result["stderr_safe"] is True
    assert serving_report["access_log_no_forged_lines"] is True
    assert serving_report["access_log_safe"] is True


@pytest.mark.parametrize(
    "asset",
    [
        "admin/css/base.css",
        "admin/js/theme.js",
        "drf_spectacular_sidecar/swagger-ui-dist/swagger-ui.css",
        "drf_spectacular_sidecar/swagger-ui-dist/swagger-ui-bundle.js",
        "drf_spectacular_sidecar/swagger-ui-dist/swagger-ui-standalone-preset.js",
        "drf_spectacular_sidecar/swagger-ui-dist/favicon-32x32.png",
    ],
)
def test_whitenoise_serves_collected_hashed_assets(serving_report, asset):
    result = serving_report["assets"][asset]
    assert result["status"] == 200
    for check in ("hashed", "in_html", "nonempty", "immutable", "head", "conditional"):
        assert result[check], (asset, check)
    if asset.endswith((".css", ".js")):
        assert result["gzip"]
    assert result["type"].startswith(
        "text/css"
        if asset.endswith(".css")
        else "text/javascript"
        if asset.endswith(".js")
        else "image/png"
    )


@pytest.mark.parametrize("fault", ["owner", "id"])
def test_cleanup_refuses_foreign_application(monkeypatch, fault):
    environment = TemporaryServices()
    labels = {LABEL: environment.nonce}
    data = {"Id": "owned-id", "Config": {"Labels": labels}}
    if fault == "owner":
        labels[LABEL] = "foreign"
    else:
        data["Id"] = "foreign-id"
    monkeypatch.setattr(environment, "inspect_container", lambda container_id: data)
    remove = Mock()
    monkeypatch.setattr("test_support.production.docker", remove)
    with pytest.raises(IsolationError):
        remove_application(environment, "owned-id")
    remove.assert_not_called()


def test_gunicorn_rejects_network_with_external_access(monkeypatch):
    environment = Mock(internal=False)
    build = Mock()
    monkeypatch.setattr("test_support.production.subprocess.run", build)
    with pytest.raises(IsolationError), gunicorn_application(environment, "unused"):
        pytest.fail("An external network must never be used")
    build.assert_not_called()


def test_build_context_never_reads_working_secrets_and_cleans_up(tmp_path, monkeypatch):
    source = tmp_path / "project"
    allowed = {
        "Dockerfile",
        ".dockerignore",
        "requirements.txt",
        "manage.py",
        "config/wsgi.py",
        "crypto/urls.py",
        "crypto/migrations/__init__.py",
    }
    for name in allowed | set(SECRET_FILES):
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(
            b"source" if name in allowed else b"working-secret-must-not-be-read"
        )
    read = Path.read_bytes

    def guarded_read(path):
        if path.is_relative_to(source):
            assert path.relative_to(source).as_posix() in allowed
        return read(path)

    monkeypatch.setattr(production, "ROOT", source)
    monkeypatch.setattr(Path, "read_bytes", guarded_read)
    with build_context() as context:
        files = {
            path.relative_to(context).as_posix()
            for path in context.rglob("*")
            if path.is_file()
        }
        assert files == allowed | set(SECRET_FILES)
        for name in allowed:
            assert (context / name).read_bytes() == b"source"
        for name in SECRET_FILES:
            assert (context / name).read_bytes() == SECRET_MARKER
    assert not context.exists()


@pytest.mark.parametrize("fault", ["read", "link"])
def test_build_context_cleans_up_after_source_failure(monkeypatch, fault):
    created = []
    temporary = production.TemporaryDirectory
    read = Path.read_bytes
    is_link = Path.is_symlink
    target = production.ROOT / "manage.py"

    def tracked_directory(*args, **kwargs):
        directory = temporary(*args, **kwargs)
        created.append(Path(directory.name))
        return directory

    def guarded_read(path):
        if path == target:
            raise OSError("Synthetic source read failure")
        return read(path)

    monkeypatch.setattr(production, "TemporaryDirectory", tracked_directory)
    if fault == "read":
        monkeypatch.setattr(Path, "read_bytes", guarded_read)
    else:
        monkeypatch.setattr(
            Path, "is_symlink", lambda path: path == target or is_link(path)
        )
    with pytest.raises(OSError if fault == "read" else IsolationError), build_context():
        pytest.fail("The source failure must prevent context creation")
    assert len(created) == 1 and not created[0].exists()


@pytest.mark.parametrize("fault", ["no_rules", "all_config_files"])
def test_dockerignore_regression_is_detected_on_real_docker(isolated_services, fault):
    with build_context() as context:
        ignore = context / ".dockerignore"
        rules = ignore.read_text("utf-8")
        ignore.write_text(
            ""
            if fault == "no_rules"
            else rules.replace("!config/**/*.py", "!config/**"),
            encoding="utf-8",
        )
        with pytest.raises(IsolationError, match="build context"):
            verify_build_context(isolated_services, context)


def _tar_bytes(files):
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, BytesIO(data))
    return buffer.getvalue()


@pytest.mark.parametrize("leak", [None, "metadata", "layer", "removed", "filename"])
def test_image_check_reads_metadata_and_all_layers(tmp_path, monkeypatch, leak):
    environment = TemporaryServices()
    layers = [{"app/first.txt": b"safe"}, {"app/last.txt": b"safe"}]
    config = b"{}"
    if leak == "metadata":
        config = json.dumps({"config": {"Env": [SECRET_MARKER.decode()]}}).encode()
    elif leak in {"layer", "removed"}:
        layers[0 if leak == "removed" else 1]["app/removed.txt"] = SECRET_MARKER
        if leak == "removed":
            layers[1]["app/.wh.removed.txt"] = b""
    elif leak == "filename":
        layers[1]["app/config/private.key"] = b""
    artifact = tmp_path / "image.tar"
    artifact.write_bytes(
        _tar_bytes(
            {
                "manifest.json": json.dumps(
                    [{"Config": "config.json", "Layers": ["first.tar", "last.tar"]}]
                ).encode(),
                "config.json": config,
                "first.tar": _tar_bytes(layers[0]),
                "last.tar": _tar_bytes(layers[1]),
            }
        )
    )

    def docker(*args):
        if args == ("image", "inspect", "owned-image"):
            return json.dumps(
                [
                    {
                        "Id": "owned-image",
                        "Config": {"Labels": {LABEL: environment.nonce}},
                    }
                ]
            )
        assert args[:3] == ("image", "save", "--output") and args[-1] == "owned-image"
        shutil.copyfile(artifact, args[3])
        return ""

    monkeypatch.setattr(production, "docker", docker)
    if leak is None:
        assert verify_image(environment, "owned-image") is True
    else:
        with pytest.raises(IsolationError, match="синтетический секрет"):
            verify_image(environment, "owned-image")


@pytest.mark.parametrize("fault", ["owner", "id"])
def test_image_check_refuses_foreign_image_before_saving(monkeypatch, fault):
    environment = TemporaryServices()
    metadata = {
        "Id": "owned-image",
        "Config": {
            "Labels": {LABEL: "foreign" if fault == "owner" else environment.nonce}
        },
    }
    if fault == "id":
        metadata["Id"] = "foreign-image"
    inspect = Mock(return_value=json.dumps([metadata]))
    monkeypatch.setattr(production, "docker", inspect)
    with pytest.raises(IsolationError):
        verify_image(environment, "owned-image")
    inspect.assert_called_once_with("image", "inspect", "owned-image")


@pytest.mark.parametrize(
    "fault",
    ["network", "mount", "privileged", "writable", "cmd", "entrypoint", "static"],
)
def test_application_verification_rejects_unsafe_container(fault):
    environment = Mock(network_id="owned-network")
    host = {"Privileged": False, "ReadonlyRootfs": True}
    mounts = [{"Type": "tmpfs", "Destination": "/tmp"}]
    image_config = {"Cmd": ["gunicorn"], "Entrypoint": None}
    config: dict[str, object] = {"User": "app", **image_config}
    network = {"NetworkID": "owned-network"}
    data = {
        "Id": "owned-container",
        "Image": "owned-image",
        "State": {"Running": True},
        "Config": config,
        "HostConfig": host,
        "Mounts": mounts,
        "NetworkSettings": {"Networks": {"test": network}},
    }
    environment.inspect_container.return_value = data
    verify_application(environment, "owned-container", "owned-image", image_config)
    if fault == "network":
        network["NetworkID"] = "foreign-network"
    elif fault == "mount":
        mounts[0]["Type"] = "bind"
    elif fault == "privileged":
        host["Privileged"] = True
    elif fault == "writable":
        host["ReadonlyRootfs"] = False
    elif fault == "cmd":
        config["Cmd"] = ["sh", "-c", "collectstatic && gunicorn"]
    elif fault == "entrypoint":
        config["Entrypoint"] = ["sh"]
    else:
        mounts[0]["Destination"] = "/app/staticfiles"
    with pytest.raises(IsolationError):
        verify_application(environment, "owned-container", "owned-image", image_config)
