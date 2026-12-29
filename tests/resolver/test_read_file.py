"""Resolver read_file returns numbered line windows."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from resolver.budget import SharedBudget
from resolver.contracts import load_profile
from resolver.tools import PolicyViolation, ResolverTools, schemas_for
from resolver.workspace import open_workspace, resolve_base
from fakes import FakeChecks

HARNESS_ROOT = Path(__file__).resolve().parents[2]
PROFILE_PATH = HARNESS_ROOT / "profiles" / "benchmark.toml"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _mini_repo(tmp_path: Path, *, extra: dict[str, str] | None = None) -> Path:
    repo = tmp_path / "src"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "app").mkdir()
    (repo / "tests").mkdir()
    (repo / "app" / "calc.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    for relative, content in (extra or {}).items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    return repo


def _tools(work, phase: str) -> ResolverTools:
    profile = load_profile(PROFILE_PATH)
    return ResolverTools(
        work,
        profile,
        checks=FakeChecks(),
        budget=SharedBudget(profile.budget),
        phase=phase,
        public_nodes=("tests/test_calc.py::test_ok",),
    )


def _long_file(lines: int = 120) -> str:
    return "".join(f"line {index:03d}\n" for index in range(1, lines + 1))


def test_read_file_schema_accepts_offset_and_limit() -> None:
    schema = next(item for item in schemas_for("REPRODUCE") if item["function"]["name"] == "read_file")
    properties = schema["function"]["parameters"]["properties"]
    assert set(properties) == {"path", "offset", "limit"}
    assert schema["function"]["parameters"]["required"] == ["path"]
    text = json.dumps(schema, ensure_ascii=False)
    assert "100" in text
    assert "offset" in schema["function"]["description"].lower() or "line" in schema["function"]["description"].lower()


def test_short_file_returns_numbered_full_text(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    with open_workspace(repo, sha, profile, out=None) as work:
        text = _tools(work, "REPRODUCE").dispatch("read_file", {"path": "app/calc.py"}).text
    assert text.startswith("app/calc.py lines 1-1 of 1")
    assert "     1|VALUE = 1" in text
    assert "more lines remain" not in text


def test_default_window_is_first_hundred_lines(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path, extra={"app/lines.py": _long_file(120)})
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    with open_workspace(repo, sha, profile, out=None) as work:
        text = _tools(work, "REPRODUCE").dispatch("read_file", {"path": "app/lines.py"}).text
    assert text.startswith("app/lines.py lines 1-100 of 120")
    assert "     1|line 001" in text
    assert "   100|line 100" in text
    assert "line 101" not in text
    assert "more lines remain; read_file offset=101" in text


def test_offset_and_limit_select_a_range(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path, extra={"app/lines.py": _long_file(120)})
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    with open_workspace(repo, sha, profile, out=None) as work:
        text = _tools(work, "REPRODUCE").dispatch(
            "read_file",
            {"path": "app/lines.py", "offset": 101, "limit": 10},
        ).text
    assert text.startswith("app/lines.py lines 101-110 of 120")
    assert "   101|line 101" in text
    assert "   110|line 110" in text
    assert "line 100" not in text
    assert "line 111" not in text
    assert "more lines remain; read_file offset=111" in text


def test_invalid_offset_and_limit_are_correctable_errors(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path, extra={"app/lines.py": _long_file(20)})
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    with open_workspace(repo, sha, profile, out=None) as work:
        tools = _tools(work, "REPRODUCE")
        zero = tools.dispatch("read_file", {"path": "app/lines.py", "offset": 0})
        past = tools.dispatch("read_file", {"path": "app/lines.py", "offset": 21})
        bad_limit = tools.dispatch("read_file", {"path": "app/lines.py", "limit": -1})
        text_offset = tools.dispatch("read_file", {"path": "app/lines.py", "offset": "2"})
    assert zero.text.startswith("Error:")
    assert past.text.startswith("Error:")
    assert bad_limit.text.startswith("Error:")
    assert text_offset.text.startswith("Error:")


def test_path_escape_and_utf8_errors_are_unchanged(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    with open_workspace(repo, sha, profile, out=None) as work:
        tools = _tools(work, "REPRODUCE")
        with pytest.raises(PolicyViolation):
            tools.dispatch("read_file", {"path": "../secret.txt"})
        missing = tools.dispatch("read_file", {"path": "app/missing.py"})
        assert "not found" in missing.text.lower()
        binary = work.base / "app" / "blob.py"
        binary.write_bytes(b"\xff\xfe not utf-8")
        tools.visible.add("app/blob.py")
        bad = tools.dispatch("read_file", {"path": "app/blob.py"})
        assert "utf-8" in bad.text.lower()


def test_repair_read_sees_edited_lines(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    with open_workspace(repo, sha, profile, out=None) as work:
        tools = _tools(work, "REPAIR")
        tools.dispatch("edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"})
        text = tools.dispatch("read_file", {"path": "app/calc.py", "offset": 1, "limit": 1}).text
        baseline = (work.base / "app" / "calc.py").read_text(encoding="utf-8")
    assert "     1|VALUE = 2" in text
    assert baseline == "VALUE = 1\n"
