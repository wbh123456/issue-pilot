"""Probe whether official SWE-bench images work under Issue Pilot sandbox flags."""

from __future__ import annotations

import subprocess

IMAGE = "swebench/sweb.eval.x86_64.pallets_1776_flask-4992:latest"


def run(args: list[str]) -> None:
    proc = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace")
    print("CMD", " ".join(args))
    print("exit", proc.returncode)
    print((proc.stdout or "")[-1500:])
    print((proc.stderr or "")[-1500:])
    print("---")


def main() -> None:
    run(["docker", "run", "--rm", "--network", "none", IMAGE, "bash", "-lc", "which pytest; which python; python -V; ls /testbed | head"])
    run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=64m",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--workdir",
            "/workspace",
            IMAGE,
            "bash",
            "-lc",
            "which pytest || true; python -m pytest --version || true; ls /workspace || true",
        ]
    )


if __name__ == "__main__":
    main()
