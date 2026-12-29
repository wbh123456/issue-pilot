"""Phase permissions and source-edit boundaries."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from agent.loop import run_loop
from resolver.budget import SharedBudget
from resolver.contracts import load_profile
from resolver.tools import PolicyViolation, ResolverTools, schemas_for
from resolver.workspace import open_workspace, resolve_base
from fakes import FakeChecks, FakeClient, ToolCall, tool_response

HARNESS_ROOT = Path(__file__).resolve().parents[2]
PROFILE_PATH = HARNESS_ROOT / "profiles" / "benchmark.toml"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _mini_repo(tmp_path: Path, *, newline: str = "\n") -> Path:
    repo = tmp_path / "src"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "app").mkdir()
    (repo / "tests").mkdir()
    (repo / "app" / "calc.py").write_bytes(f"VALUE = 1{newline}".encode("utf-8"))
    (repo / "tests" / "test_calc.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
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


def test_repro_phase_cannot_edit(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    with open_workspace(repo, sha, profile, out=None) as work:
        before = (work.edit / "app" / "calc.py").read_bytes()
        tools = _tools(work, "REPRODUCE")
        with pytest.raises(PolicyViolation, match="not allowed"):
            tools.dispatch("edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"})
        assert (work.edit / "app" / "calc.py").read_bytes() == before
        assert (work.base / "app" / "calc.py").read_bytes() == before


def test_repair_edit_requires_unique_source_replace(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path, newline="\r\n")
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    with open_workspace(repo, sha, profile, out=None) as work:
        tools = _tools(work, "REPAIR")
        with pytest.raises(PolicyViolation, match="full-file"):
            tools.dispatch("edit_file", {"path": "app/calc.py", "content": "VALUE = 2\n"})
        missing = tools.dispatch("edit_file", {"path": "app/calc.py", "old_str": "NOPE", "new_str": "VALUE = 2"})
        assert missing.text.startswith("Error: old_str not found")
        with pytest.raises(PolicyViolation):
            tools.dispatch("edit_file", {"path": "tests/test_calc.py", "old_str": "True", "new_str": "False"})
        updated = tools.dispatch(
            "edit_file",
            {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"},
        )
        assert updated.text.startswith("Updated")
        assert (work.edit / "app" / "calc.py").read_bytes() == b"VALUE = 2\r\n"
        preview = tools.dispatch("git_diff", {})
        assert "VALUE = 2" in preview.text


def test_path_escape_and_unknown_selector_are_rejected(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    with open_workspace(repo, sha, profile, out=None) as work:
        tools = _tools(work, "REPRODUCE")
        with pytest.raises(PolicyViolation):
            tools.dispatch("read_file", {"path": "../secret.txt"})
        with pytest.raises(PolicyViolation, match="frozen"):
            tools.dispatch("run_tests", {"selector": "frozen"})
        listed = tools.dispatch("list_files", {"path": "."})
        assert "app/" in listed.text
        text = tools.dispatch("read_file", {"path": "app/calc.py"})
        assert "VALUE = 1" in text.text


def _dispatch_batch(tools: ResolverTools, calls: list[tuple[str, dict]]) -> list[str]:
    seen: list[str] = []

    def dispatch(name: str, args: dict):
        seen.append(name)
        try:
            return tools.dispatch(name, args)
        except PolicyViolation as exc:
            return f"Error: {exc}"

    client = FakeClient([tool_response(*[ToolCall(f"c{i}", name, args) for i, (name, args) in enumerate(calls, start=1)])])
    result = run_loop(
        client=client,
        model="scripted",
        messages=[{"role": "user", "content": "go"}],
        tool_schemas=schemas_for(tools.phase),
        dispatch=dispatch,
        max_steps=1,
        stop_condition=lambda: (
            "submitted" if tools.pending_repro or tools.patch_submitted
            else "repro_rejected" if tools.repro_error
            else None
        ),
        legacy_tool_errors=False,
    )
    return seen, result


def test_submit_repro_then_edit_skips_edit(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    with open_workspace(repo, sha, profile, out=None) as work:
        before = (work.edit / "app" / "calc.py").read_bytes()
        tools = _tools(work, "REPRODUCE")
        seen, result = _dispatch_batch(
            tools,
            [
                ("submit_repro", {
                    "source": "def test_value():\n    assert True, 'marker'\n",
                    "targets": ["tests/_resolver/test_repro.py::test_value"],
                    "controls": [],
                    "evidence": {"tests/_resolver/test_repro.py::test_value": "demo"},
                    "markers": {"tests/_resolver/test_repro.py::test_value": {"message": "marker"}},
                }),
                ("edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"}),
            ],
        )
        assert seen == ["submit_repro"]
        assert result["trajectory"][1]["result"] == "skipped_after_submit"
        assert (work.edit / "app" / "calc.py").read_bytes() == before


def test_edit_then_submit_repro_rejects_edit_and_keeps_going(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    with open_workspace(repo, sha, profile, out=None) as work:
        before = (work.edit / "app" / "calc.py").read_bytes()
        tools = _tools(work, "REPRODUCE")
        seen, result = _dispatch_batch(
            tools,
            [
                ("edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"}),
                ("submit_repro", {
                    "source": "def test_value():\n    assert True, 'marker'\n",
                    "targets": ["tests/_resolver/test_repro.py::test_value"],
                    "controls": [],
                    "evidence": {"tests/_resolver/test_repro.py::test_value": "demo"},
                    "markers": {"tests/_resolver/test_repro.py::test_value": {"message": "marker"}},
                }),
            ],
        )
        assert seen == ["edit_file", "submit_repro"]
        assert result["trajectory"][0]["result"].startswith("Error:")
        assert "not allowed" in result["trajectory"][0]["result"]
        assert (work.edit / "app" / "calc.py").read_bytes() == before
        assert tools.pending_repro is not None


def test_submit_patch_then_edit_skips_later_edit(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    with open_workspace(repo, sha, profile, out=None) as work:
        tools = _tools(work, "REPAIR")
        tools.dispatch("edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"})
        seen, result = _dispatch_batch(
            tools,
            [
                ("submit_patch", {}),
                ("edit_file", {"path": "app/calc.py", "old_str": "VALUE = 2", "new_str": "VALUE = 3"}),
            ],
        )
        assert seen == ["submit_patch"]
        assert result["trajectory"][1]["result"] == "skipped_after_submit"
        assert (work.edit / "app" / "calc.py").read_bytes() == b"VALUE = 2\n"


def test_submit_repro_schema_describes_node_ids_and_markers() -> None:
    schema = next(item for item in schemas_for("REPRODUCE") if item["function"]["name"] == "submit_repro")
    text = json.dumps(schema, ensure_ascii=False)
    assert "tests/_resolver/test_repro.py::" in text
    assert "message" in text
    assert "evidence" in text


def test_invalid_submit_repro_stops_the_batch(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    with open_workspace(repo, sha, profile, out=None) as work:
        tools = _tools(work, "REPRODUCE")
        seen, result = _dispatch_batch(
            tools,
            [
                ("submit_repro", {
                    "source": "def test_value():\n    assert True, 'marker'\n",
                    "targets": ["test_value"],
                    "controls": [],
                    "evidence": {"test_value": "demo"},
                    "markers": {"test_value": "marker"},
                }),
                ("read_file", {"path": "app/calc.py"}),
            ],
        )
        assert seen == ["submit_repro"]
        assert tools.repro_error
        assert tools.pending_repro is None
        assert result["termination"] == "repro_rejected"
        assert result["trajectory"][1]["result"] == "skipped_after_submit"
