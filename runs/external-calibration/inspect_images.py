"""Inspect official SWE-bench image git state relative to dataset base_commit."""

from __future__ import annotations

import subprocess

CASES = [
    (
        "swebench/sweb.eval.x86_64.pallets_1776_flask-4992:latest",
        "4c288bc97ea371817199908d0d9b12de9dae327e",
    ),
    (
        "swebench/sweb.eval.x86_64.pylint-dev_1776_pylint-5859:latest",
        "182cc539b8154c0710fcea7e522267e42eba8899",
    ),
]


def main() -> None:
    for image, base in CASES:
        script = f"""
set -euo pipefail
cd /testbed
echo HEAD=$(git rev-parse HEAD)
echo BASE_EXISTS=$(git cat-file -t {base})
echo '--- swe-bench commit ---'
git show --stat --format=fuller HEAD
echo '--- diff base..HEAD ---'
git diff --stat {base} HEAD
echo '--- name-only ---'
git diff --name-only {base} HEAD
"""
        proc = subprocess.run(
            ["docker", "run", "--rm", "--network", "none", image, "bash", "-lc", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        print("====", image, "exit", proc.returncode)
        print(proc.stdout)
        if proc.stderr.strip():
            print(proc.stderr)


if __name__ == "__main__":
    main()
