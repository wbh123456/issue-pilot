"""CLI wiring for resolve."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import cli
from resolver.contracts import ResolveResult
from fakes import FakeChecks, FakeClient, ToolCall, tool_response

HARNESS_ROOT = Path(__file__).resolve().parents[2]
PROFILE_PATH = HARNESS_ROOT / "profiles" / "benchmark.toml"
TARGET = "tests/_resolver/test_repro.py::test_value"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _mini_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "src"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "app").mkdir()
    (repo / "tests").mkdir()
    (repo / "app" / "calc.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    (repo / "app" / "calc.py").write_text("VALUE = 1\n# dirty\n", encoding="utf-8")
    (repo / "notes.txt").write_text("untracked\n", encoding="utf-8")
    return repo


def _fingerprint(repo: Path) -> tuple[str, bytes, bytes, str]:
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"]).decode("ascii")
    index = subprocess.check_output(["git", "-C", str(repo), "ls-files", "--stage", "-z"])
    status = subprocess.check_output(
        ["git", "-C", str(repo), "status", "--porcelain=v1", "-z", "--untracked-files=all"]
    )
    digest = hashlib.sha256()
    for path in sorted(repo.rglob("*")):
        if path.is_file() and ".git" not in path.parts:
            digest.update(path.relative_to(repo).as_posix().encode("utf-8"))
            digest.update(path.read_bytes())
    return head, index, status, digest.hexdigest()


def test_resolve_cli_maps_missing_args_to_infra(tmp_path: Path) -> None:
    assert cli.main(["resolve"]) == 3


def test_resolve_cli_returns_controller_exit_code(monkeypatch, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    issue = tmp_path / "issue.md"
    issue.write_text("bug\n", encoding="utf-8")
    out = tmp_path / "out"

    class _Work:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("resolver.workspace.resolve_base", lambda repo, rev: "a" * 40)
    monkeypatch.setattr("resolver.workspace.open_workspace", lambda *args, **kwargs: _Work())
    monkeypatch.setattr("agent.client.create_client", lambda: object())
    monkeypatch.setattr(
        "resolver.controller.resolve",
        lambda *args, **kwargs: ResolveResult(
            status="FAILED",
            reason="NO_PATCH",
            bundle_dir=out,
            candidate_sha256=None,
            counters={},
            exit_code=1,
        ),
    )
    code = cli.main([
        "resolve",
        "--repo", str(repo),
        "--base", "HEAD",
        "--issue-file", str(issue),
        "--profile", str(PROFILE_PATH),
        "--out", str(out),
    ])
    assert code == 1


def test_resolve_cli_without_touching_repo(monkeypatch, tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    issue = tmp_path / "issue.md"
    issue.write_text("VALUE should be 2\n", encoding="utf-8")
    out = tmp_path / "run-cli"
    before = _fingerprint(repo)
    client = FakeClient([
        tool_response(ToolCall("r1", "submit_repro", {
            "source": "def test_value():\n    from app.calc import VALUE\n    assert VALUE == 2, 'value_is_two'\n",
            "targets": [TARGET],
            "controls": [],
            "evidence": {TARGET: "VALUE should be 2"},
            "markers": {TARGET: {"message": "value_is_two"}},
        })),
        tool_response(ToolCall("e1", "edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"})),
        tool_response(ToolCall("s1", "submit_patch", {})),
    ])
    monkeypatch.setattr("agent.client.create_client", lambda: client)
    monkeypatch.setattr("resolver.controller.CheckCollector", FakeChecks)
    monkeypatch.setattr("resolver.controller.resolve_image_id", lambda profile: "fake-image")
    code = cli.main([
        "resolve",
        "--repo", str(repo),
        "--base", "HEAD",
        "--issue-file", str(issue),
        "--profile", str(PROFILE_PATH),
        "--out", str(out),
        "--model", "scripted",
    ])
    assert code == 0
    assert _fingerprint(repo) == before
    assert (out / "fix.patch").is_file()
    assert (out / "trace.jsonl").is_file()
