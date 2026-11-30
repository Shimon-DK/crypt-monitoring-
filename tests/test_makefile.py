"""Проверяет рецепты Make и formatter только на собственной временной копии."""

import json
import os
import re
import shlex
import shutil
import site
import subprocess
import sys
import venv
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def target_recipe(target):
    text = (ROOT / "Makefile").read_text(encoding="utf-8")
    match = re.search(rf"^{re.escape(target)}:([^\n]*)\n((?:\t[^\n]*\n)+)", text, re.M)
    assert match is not None, f"Не найдена цель {target}"
    return match[1].split(), [line.strip() for line in match[2].splitlines()]


def test_up_delegates_dependencies_and_build_to_compose():
    assert target_recipe("up") == ([], ["$(COMPOSE) up -d --wait --build"])


def test_maintenance_migrate_remains_separate():
    assert target_recipe("migrate") == (
        [],
        [
            "$(COMPOSE) stop nginx beat worker web",
            "$(COMPOSE) up -d --wait db redis",
            "$(COMPOSE) up --no-deps --force-recreate --exit-code-from migrate migrate",
        ],
    )


def test_quality_checks_format_without_writing():
    assert target_recipe("quality") == (
        ["lint", "format-check"],
        ["$(PYTHON) -B tools/run_quality.py mypy ."],
    )
    phony = re.search(r"^\.PHONY:(.*)$", (ROOT / "Makefile").read_text(), re.M)
    assert phony is not None and {"format", "format-check"} <= set(phony[1].split())


def test_readme_documents_launch_and_format_commands():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "Invoke-Compose up -d --wait --build" in text
    assert "`make format-check`" in text
    assert "`make migrate`" in text
    assert "production" in text and "rollback" in text
    assert "Invoke-Compose up -d --wait --no-deps web worker" not in text


@pytest.fixture
def workspace(tmp_path):
    for name in ("Makefile", "pyproject.toml", "tools/run_quality.py"):
        destination = tmp_path / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, destination)
    # Настоящая временная .venv читает уже установленные зависимости без pip.
    directory = tmp_path / ".venv"
    venv.create(directory, with_pip=False)
    packages = directory / (
        "Lib/site-packages"
        if os.name == "nt"
        else (
            f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
        )
    )
    (packages / "project_dependencies.pth").write_text(
        "\n".join(site.getsitepackages()) + "\n", encoding="utf-8"
    )
    return tmp_path


def recipe_process(workspace, target):
    _, recipes = target_recipe(target)
    assert len(recipes) == 1
    arguments = shlex.split(recipes[0])
    assert arguments[:3] == ["$(PYTHON)", "-B", "tools/run_quality.py"]
    return subprocess.run(
        [sys.executable, *arguments[1:]],
        cwd=workspace,
        env={**os.environ, "RUFF_NO_CACHE": "true", "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_format_recipe_really_formats_copy(workspace):
    source = workspace / "example.py"
    source.write_text("value=1\n", encoding="utf-8")
    result = recipe_process(workspace, "format")
    assert result.returncode == 0, result.stderr
    assert source.read_text(encoding="utf-8") == "value = 1\n"


def test_format_check_recipe_never_writes(workspace):
    source = workspace / "example.py"
    original = b"value=1\n"
    source.write_bytes(original)
    result = recipe_process(workspace, "format-check")
    assert result.returncode == 1, result.stdout + result.stderr
    assert source.read_bytes() == original


def test_format_recipe_preserves_pytest_temp(workspace):
    directory = workspace / "pytest-temp"
    directory.mkdir()
    originals = {
        directory / "user_file.py": b"value=1\n",
        directory / "LICENSE.md": b"```python\nvalue=1\n```\n",
    }
    for path, content in originals.items():
        path.write_bytes(content)
    result = recipe_process(workspace, "format")
    assert result.returncode == 0, result.stderr
    for path, content in originals.items():
        assert path.read_bytes() == content


@pytest.fixture
def gnu_make():
    executable = shutil.which("make")
    if executable is None:
        pytest.skip("Для проверки исполнения рецептов нужен настоящий GNU Make")
    version = subprocess.run(
        [executable, "--version"], capture_output=True, text=True, check=True
    )
    assert version.stdout.startswith("GNU Make ")
    return executable


def make_process(workspace, gnu_make, target, *options, **environment):
    return subprocess.run(
        [
            gnu_make,
            "--no-print-directory",
            "COMPOSE=$(PYTHON) -B compose_probe.py",
            *options,
            target,
        ],
        cwd=workspace,
        env={**os.environ, **environment},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize("exit_code", [0, 19])
def test_make_up_passes_recipe_and_rejects_compose_failure(
    workspace, gnu_make, exit_code
):
    (workspace / "compose_probe.py").write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path('calls.json').write_text(json.dumps(sys.argv[1:]))\n"
        "raise SystemExit(int(os.environ['COMPOSE_EXIT_CODE']))\n",
        encoding="utf-8",
    )
    result = make_process(workspace, gnu_make, "up", COMPOSE_EXIT_CODE=str(exit_code))
    assert (result.returncode == 0) == (exit_code == 0)
    assert json.loads((workspace / "calls.json").read_text()) == [
        "up",
        "-d",
        "--wait",
        "--build",
    ]


@pytest.mark.parametrize("fail_format", [False, True])
def test_make_quality_order_and_failure(workspace, gnu_make, fail_format):
    (workspace / "tools/run_quality.py").write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "with Path('calls.jsonl').open('a') as stream:\n"
        " stream.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "raise SystemExit(7 if os.environ['FAIL_FORMAT'] == '1' "
        "and sys.argv[1:3] == ['ruff', 'format'] else 0)\n",
        encoding="utf-8",
    )
    result = make_process(
        workspace, gnu_make, "quality", FAIL_FORMAT=str(int(fail_format))
    )
    expected = [["ruff", "check", "."], ["ruff", "format", "--check", "."]]
    if not fail_format:
        expected.append(["mypy", "."])
    assert (result.returncode == 0) != fail_format
    calls = (workspace / "calls.jsonl").read_text().splitlines()
    assert [json.loads(line) for line in calls] == expected


@pytest.mark.parametrize(
    "target", ["up", "migrate", "format", "format-check", "quality"]
)
def test_make_dry_run_does_not_execute_commands(workspace, gnu_make, target):
    result = make_process(workspace, gnu_make, target, "-n")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip()
    assert not (workspace / "calls.json").exists()
    assert not (workspace / "calls.jsonl").exists()
