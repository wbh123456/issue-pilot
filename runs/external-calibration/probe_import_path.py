"""See which tree the official images import from."""

from __future__ import annotations

import subprocess

CASES = [
    (
        "swebench/sweb.eval.x86_64.pallets_1776_flask-4992:latest",
        "import flask, pathlib; print(flask.__file__); print(pathlib.Path('.').resolve())",
    ),
    (
        "swebench/sweb.eval.x86_64.pylint-dev_1776_pylint-5859:latest",
        "import pylint, pathlib; print(pylint.__file__); print(pathlib.Path('.').resolve())",
    ),
]


def main() -> None:
    for image, code in CASES:
        for workdir in ("/testbed", "/workspace"):
            proc = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    "none",
                    "--workdir",
                    workdir,
                    image,
                    "python",
                    "-c",
                    code,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            print("====", image, "workdir", workdir, "exit", proc.returncode)
            print(proc.stdout)
            print(proc.stderr)


if __name__ == "__main__":
    main()
