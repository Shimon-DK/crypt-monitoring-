"""Запускает хуки через окружение проекта независимо от активации .venv."""

import os
import subprocess
import sys
from pathlib import Path


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    executable = (
        root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    )
    return subprocess.run(
        [str(executable), "-B", "-m", *sys.argv[1:]], cwd=root, check=False
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
