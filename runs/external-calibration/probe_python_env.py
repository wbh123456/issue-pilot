"""Compare default python vs conda testbed in official images."""

from __future__ import annotations

import subprocess

CASES = [
    "swebench/sweb.eval.x86_64.pallets_1776_flask-4992:latest",
    "swebench/sweb.eval.x86_64.pylint-dev_1776_pylint-5859:latest",
]


def run(image: str, argv: list[str]) -> None:
    proc = subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "--workdir", "/testbed", image, *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    print("====", image, argv, "exit", proc.returncode)
    print(proc.stdout)
    print(proc.stderr)


def main() -> None:
    for image in CASES:
        run(image, ["python", "-V"])
        run(image, ["bash", "-lc", "python -V; python -c 'import sys; print(sys.executable)'"])
        pkg = "flask" if "flask" in image else "pylint"
        run(image, ["bash", "-lc", f"python -c 'import {pkg}; print({pkg}.__file__)'"])
        run(image, ["bash", "-lc", "which pytest; pytest --version"])
        run(image, ["pytest", "--version"])


if __name__ == "__main__":
    main()
