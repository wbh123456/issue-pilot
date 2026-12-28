"""Scripted controller flows on a mini repository."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from resolver.artifacts import load_verified_bundle
from resolver.budget import SharedBudget
from resolver.contracts import VIEW_LOCAL, ResolveRequest, load_profile
from resolver.controller import resolve
from resolver.workspace import open_workspace, resolve_base
from fakes import FakeChecks, FakeClient, ToolCall, text_response, tool_response

HARNESS_ROOT = Path(__file__).resolve().parents[2]
PROFILE_PATH = HARNESS_ROOT / "profiles" / "benchmark.toml"
TARGET = "tests/_resolver/test_repro.py::test_value"
REPRO_SOURCE = (
    "def test_value():\n"
    "    from app.calc import VALUE\n"
    "    assert VALUE == 2, 'value_is_two'\n"
)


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
    return repo


def _repro_args() -> dict:
    return {
        "source": REPRO_SOURCE,
        "targets": [TARGET],
        "controls": [],
        "evidence": {TARGET: "VALUE should be 2"},
        "markers": {TARGET: {"message": "value_is_two"}},
    }


def _profile_with(**budget_overrides):
    profile = load_profile(PROFILE_PATH)
    if not budget_overrides:
        return profile
    payload = PROFILE_PATH.read_text(encoding="utf-8")
    for key, value in budget_overrides.items():
        payload = payload.replace(
            f"{key} = {getattr(profile.budget, key)}",
            f"{key} = {value}",
        )
        if f"{key} = {value}" not in payload:
            raise AssertionError(f"failed to override budget.{key}")
    from resolver.contracts import parse_profile_bytes

    rewritten = parse_profile_bytes(payload.encode("utf-8"))
    for key, value in budget_overrides.items():
        if getattr(rewritten.budget, key) != value:
            raise AssertionError(f"budget.{key} is {getattr(rewritten.budget, key)!r}")
    return rewritten


def test_scripted_success_seals_verified_bundle(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    out = tmp_path / "run"
    client = FakeClient([
        tool_response(ToolCall("r1", "submit_repro", _repro_args())),
        tool_response(ToolCall("e1", "edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"})),
        tool_response(ToolCall("s1", "submit_patch", {})),
    ])
    req = ResolveRequest(issue="VALUE should be 2", base_sha=sha, profile=profile, view=VIEW_LOCAL)
    with open_workspace(repo, sha, profile, out=out) as work:
        result = resolve(req, work, client, model="scripted", checks=FakeChecks(), budget=SharedBudget(profile.budget))
        events = [item["name"] for item in json.loads((out / "manifest.json").read_text(encoding="utf-8"))["events"]]
    assert result.status == "VERIFIED"
    assert result.exit_code == 0
    assert events.index("repro_frozen") < events.index("first_edit")
    loaded = load_verified_bundle(out)
    assert loaded.patch.data == (out / "attempts" / "01.patch").read_bytes()
    assert (out / "fix.patch").read_bytes() == (out / "attempts" / "01.patch").read_bytes()
    assert (repo / "app" / "calc.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_no_patch_when_model_stops_without_edit(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    out = tmp_path / "run-nopatch"
    client = FakeClient([
        tool_response(ToolCall("r1", "submit_repro", _repro_args())),
        text_response("already fixed"),
    ])
    req = ResolveRequest(issue="VALUE should be 2", base_sha=sha, profile=profile, view=VIEW_LOCAL)
    with open_workspace(repo, sha, profile, out=out) as work:
        result = resolve(req, work, client, model="scripted", checks=FakeChecks())
    assert result.status == "FAILED"
    assert result.reason == "NO_PATCH"
    assert not (out / "fix.patch").exists()
    assert (out / "manifest.json").is_file()


def test_shared_budget_counts_across_phases(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = _profile_with(model_calls=1)
    out = tmp_path / "run-budget"
    client = FakeClient([
        tool_response(ToolCall("r1", "submit_repro", _repro_args())),
        tool_response(ToolCall("e1", "edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"})),
        tool_response(ToolCall("s1", "submit_patch", {})),
    ])
    req = ResolveRequest(issue="VALUE should be 2", base_sha=sha, profile=profile, view=VIEW_LOCAL)
    budget = SharedBudget(profile.budget)
    with open_workspace(repo, sha, profile, out=out) as work:
        result = resolve(req, work, client, model="scripted", checks=FakeChecks(), budget=budget)
    assert budget.model_calls == 1
    assert result.status == "NEEDS_HUMAN"
    assert result.reason == "BUDGET_EXHAUSTED"
    trace = (out / "trace.jsonl").read_text(encoding="utf-8")
    assert "elapsed_s" in trace
    assert "usage" in trace


def test_failed_candidate_feeds_expected_actual_on_retry(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    out = tmp_path / "run-retry"
    client = FakeClient([
        tool_response(ToolCall("r1", "submit_repro", _repro_args())),
        tool_response(ToolCall("e1", "edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 1  # pending"})),
        tool_response(ToolCall("s1", "submit_patch", {})),
        tool_response(ToolCall("e2", "edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1  # pending", "new_str": "VALUE = 2"})),
        tool_response(ToolCall("s2", "submit_patch", {})),
    ])
    req = ResolveRequest(issue="VALUE should be 2", base_sha=sha, profile=profile, view=VIEW_LOCAL)
    with open_workspace(repo, sha, profile, out=out) as work:
        result = resolve(req, work, client, model="scripted", checks=FakeChecks(), budget=SharedBudget(profile.budget))
    assert result.status == "VERIFIED", result.reason
    retry = [call for call in client.calls if "Attempt: 2" in call["messages"][1]["content"]]
    assert retry
    feedback = retry[0]["messages"][1]["content"]
    assert "REPRO_STILL_FAILS" in feedback
    assert "expected" in feedback
    assert "actual" in feedback
    assert (out / "attempts" / "02.patch").is_file()


def _invalid_repro_args() -> dict:
    return {
        "source": REPRO_SOURCE,
        "targets": ["test_value"],
        "controls": [],
        "evidence": {"test_value": "VALUE should be 2"},
        "markers": {"test_value": "value_is_two"},
    }


def test_repro_prompt_includes_submit_contract(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    out = tmp_path / "run-prompt"
    client = FakeClient([
        tool_response(ToolCall("r1", "submit_repro", _repro_args())),
        tool_response(ToolCall("e1", "edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"})),
        tool_response(ToolCall("s1", "submit_patch", {})),
    ])
    req = ResolveRequest(issue="VALUE should be 2", base_sha=sha, profile=profile, view=VIEW_LOCAL)
    with open_workspace(repo, sha, profile, out=out) as work:
        result = resolve(req, work, client, model="scripted", checks=FakeChecks(), budget=SharedBudget(profile.budget))
    assert result.status == "VERIFIED", result.reason
    prompt = client.calls[0]["messages"][0]["content"]
    assert "tests/_resolver/test_repro.py::test_" in prompt
    assert '{"message":' in prompt
    schema = next(item for item in client.calls[0]["tools"] if item["function"]["name"] == "submit_repro")
    assert "tests/_resolver/test_repro.py::" in schema["function"]["description"]


def test_invalid_repro_stops_and_feeds_error_on_revision(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    out = tmp_path / "run-repro-retry"
    client = FakeClient([
        tool_response(ToolCall("r1", "submit_repro", _invalid_repro_args())),
        tool_response(ToolCall("r2", "submit_repro", _repro_args())),
        tool_response(ToolCall("e1", "edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"})),
        tool_response(ToolCall("s1", "submit_patch", {})),
    ])
    req = ResolveRequest(issue="VALUE should be 2", base_sha=sha, profile=profile, view=VIEW_LOCAL)
    with open_workspace(repo, sha, profile, out=out) as work:
        result = resolve(req, work, client, model="scripted", checks=FakeChecks(), budget=SharedBudget(profile.budget))
    assert result.status == "VERIFIED", result.reason
    assert len(client.calls) == 4
    revision = client.calls[1]["messages"][1]["content"]
    assert "Feedback:" in revision
    assert "tests/_resolver/test_repro.py" in revision
    events = [item["name"] for item in json.loads((out / "manifest.json").read_text(encoding="utf-8"))["events"]]
    assert "repro_rejected" in events
    assert events.index("repro_rejected") < events.index("repro_frozen")


def test_two_invalid_repros_end_as_repro_failed(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    out = tmp_path / "run-repro-failed"
    client = FakeClient([
        tool_response(ToolCall("r1", "submit_repro", _invalid_repro_args())),
        tool_response(ToolCall("r2", "submit_repro", _invalid_repro_args())),
    ])
    req = ResolveRequest(issue="VALUE should be 2", base_sha=sha, profile=profile, view=VIEW_LOCAL)
    with open_workspace(repo, sha, profile, out=out) as work:
        result = resolve(req, work, client, model="scripted", checks=FakeChecks(), budget=SharedBudget(profile.budget))
    assert result.status == "NEEDS_HUMAN"
    assert result.reason == "REPRO_FAILED"
    assert len(client.calls) == 2
    assert not (out / "fix.patch").exists()
