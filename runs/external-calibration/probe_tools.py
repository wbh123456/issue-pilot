"""Check whether official images expose ruff and git on the default PATH."""

from __future__ import annotations

import subprocess

IMAGES = [
    "swebench/sweb.eval.x86_64.pallets_1776_flask-4992:latest",
    "swebench/sweb.eval.x86_64.pylint-dev_1776_pylint-5859:latest",
]


def main() -> None:
    for image in IMAGES:
        for argv in (
            ["bash", "-lc", "which ruff || true; which git; echo PATH=$PATH"],
            ["git", "--version"],
            ["ruff", "--version"],
        ):
            proc = subprocess.run(
                ["docker", "run", "--rm", "--network", "none", image, *argv],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            print("====", image, argv, "exit", proc.returncode)
            print((proc.stdout or proc.stderr or "")[:500])


if __name__ == "__main__":
    main()
