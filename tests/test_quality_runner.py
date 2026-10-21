import os
import shlex
import shutil
import site
import subprocess
import sys
import venv
from pathlib import Path

import pytest


def isolated_environment() -> dict[str, str]:
    return {
        name: value
        for name, value in os.environ.items()
        if name.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "COMSPEC", "PATHEXT"}
    }


def run_quality_without_environment(
    working_directory: Path, *arguments: str
) -> subprocess.CompletedProcess[str]:
    root = Path(__file__).resolve().parents[1]
    environment = isolated_environment()
    environment["PATH"] = ""
    environment["VIRTUAL_ENV"] = str(working_directory / "foreign-environment")
    return subprocess.run(
        [sys.executable, "-B", str(root / "tools/run_quality.py"), *arguments],
        cwd=working_directory,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize("module", ["ruff", "mypy"])
def test_quality_runner_uses_project_dependencies_without_activation(tmp_path, module):
    result = run_quality_without_environment(tmp_path, module, "--version")

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(f"{module} ")


def test_quality_runner_preserves_failure_without_modifying_input(tmp_path):
    invalid_source = tmp_path / "unused_import.py"
    original = "import os\n"
    invalid_source.write_text(original, encoding="utf-8")

    result = run_quality_without_environment(
        tmp_path, "ruff", "check", "--no-cache", "--select", "F401", str(invalid_source)
    )

    assert result.returncode == 1
    assert "F401" in result.stdout
    assert invalid_source.read_text(encoding="utf-8") == original


def test_pre_commit_runs_without_python_on_path_and_rejects_unsupported_language(
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[1]
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "tools").mkdir()
    shutil.copyfile(root / "tools/run_quality.py", repository / "tools/run_quality.py")
    config = repository / ".pre-commit-config.yaml"
    original = (root / config.name).read_text(encoding="utf-8")
    config.write_text(original, encoding="utf-8")
    (repository / "probe.py").write_text("value: int = 1\n", encoding="utf-8")

    # Временная .venv использует готовые зависимости проекта без установки пакетов.
    project_venv = repository / ".venv"
    venv.create(project_venv, with_pip=False)
    packages = project_venv / (
        "Lib/site-packages"
        if os.name == "nt"
        else (
            f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
        )
    )
    (packages / "project_dependencies.pth").write_text(
        "\n".join(site.getsitepackages()) + "\n", encoding="utf-8"
    )

    # В PATH доступен только Git; общий /usr/bin мог бы вернуть системный python.
    git = shutil.which("git")
    assert git is not None
    binary_directory = tmp_path / "path"
    binary_directory.mkdir()
    environment = isolated_environment()
    if os.name == "nt":
        (binary_directory / "git.cmd").write_text(
            '@"%CRYPT_TEST_GIT_EXECUTABLE%" %*\n', encoding="utf-8"
        )
        environment["CRYPT_TEST_GIT_EXECUTABLE"] = git
        environment["PATHEXT"] = ".COM;.EXE;.BAT;.CMD"
    else:
        launcher = binary_directory / "git"
        launcher.write_text(
            f'#!/bin/sh\nexec {shlex.quote(git)} "$@"\n', encoding="utf-8"
        )
        launcher.chmod(0o755)
    templates = tmp_path / "templates"
    templates.mkdir()
    environment.update(
        PATH=str(binary_directory),
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        PRE_COMMIT_HOME=str(tmp_path / "pre-commit"),
        VIRTUALENV_OVERRIDE_APP_DATA=str(tmp_path / "virtualenv"),
        VIRTUALENV_NO_PERIODIC_UPDATE="1",
        VIRTUALENV_SETUPTOOLS="bundle",
        PIP_CONFIG_FILE=os.devnull,
        PIP_NO_INDEX="1",
        # Опция pip имеет обратную булеву семантику: 0 отключает build isolation.
        PIP_NO_BUILD_ISOLATION="0",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        MYPY_CACHE_DIR=os.devnull,
        RUFF_NO_CACHE="true",
        PYTHONDONTWRITEBYTECODE="1",
    )
    assert "VIRTUAL_ENV" not in environment
    assert shutil.which("python", path=environment["PATH"]) is None
    subprocess.run(
        [git, "init", "--quiet", f"--template={templates}", str(repository)],
        env=environment,
        check=True,
        capture_output=True,
        timeout=30,
    )

    def run_pre_commit() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", "-m", "pre_commit", "run", "--all-files"],
            cwd=repository,
            env=environment,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    result = run_pre_commit()
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("Passed") == 3

    # Отрицательная проверка меняет только копию конфигурации во временном Git.
    config.write_text(
        original.replace("language: python", "language: unsupported"), encoding="utf-8"
    )
    rejected = run_pre_commit()
    assert rejected.returncode == 1, rejected.stdout + rejected.stderr
    assert "Executable `python` not found" in rejected.stdout

    config.write_text(original, encoding="utf-8")
    restored = run_pre_commit()
    assert restored.returncode == 0, restored.stdout + restored.stderr
    assert restored.stdout.count("Passed") == 3
