"""Scripted controller flows on a mini repository."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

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
    assert "This phase ends only when you call submit_repro." in prompt
    assert "A text reply is not a submission." in prompt
    assert "Directory listings stay in full." in prompt
    assert "The latest public test log stays in full." in prompt
    assert "Read a path again only when the needed lines are not visible." in prompt
    assert "After you can state the observed symptom, call submit_repro." in prompt
    assert "re-read a path if you need the text again" not in prompt
    repair_prompt = client.calls[1]["messages"][0]["content"]
    assert "Directory listings stay in full." in repair_prompt
    assert "The latest public test log stays in full." in repair_prompt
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


def _trace_tools(out: Path) -> list[dict]:
    rows = []
    for line in (out / "trace.jsonl").read_text(encoding="utf-8").splitlines():
        item = json.loads(line)
        if "tool" in item:
            rows.append(item)
    return rows


def test_policy_error_returns_to_model_and_is_recorded(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    out = tmp_path / "run-policy-continue"
    forbidden = {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"}
    client = FakeClient([
        tool_response(ToolCall("bad-edit", "edit_file", forbidden)),
        tool_response(ToolCall("bad-path", "read_file", {"path": "../secret.txt"})),
        tool_response(ToolCall("bad-args", "read_file", {"path": "app/calc.py", "foo": 1})),
        tool_response(ToolCall("bad-json", "read_file", "{")),
        tool_response(ToolCall("r1", "submit_repro", _repro_args())),
        tool_response(ToolCall("e1", "edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"})),
        tool_response(ToolCall("s1", "submit_patch", {})),
    ])
    req = ResolveRequest(issue="VALUE should be 2", base_sha=sha, profile=profile, view=VIEW_LOCAL)
    with open_workspace(repo, sha, profile, out=out) as work:
        result = resolve(req, work, client, model="scripted", checks=FakeChecks(), budget=SharedBudget(profile.budget))
        assert (work.base / "app" / "calc.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert result.status == "VERIFIED", result.reason
    tools = _trace_tools(out)
    rejected = [item for item in tools if item.get("rejected")]
    assert [item["tool"] for item in rejected] == ["edit_file", "read_file", "read_file", "read_file"]
    assert rejected[0]["arguments"] == forbidden
    assert "not allowed" in rejected[0]["reason"]
    assert rejected[1]["arguments"] == {"path": "../secret.txt"}
    assert rejected[2]["arguments"]["foo"] == 1
    assert "unexpected arguments" in rejected[2]["reason"]
    assert rejected[3]["arguments"] == {"_unparsed": "{"}
    assert "invalid tool arguments" in rejected[3]["reason"]
    report = (out / "report.md").read_text(encoding="utf-8")
    assert "## Tool rejections" in report
    assert "edit_file" in report
    assert "../secret.txt" in report
    assert "not allowed" in report
    follow_up = client.calls[1]["messages"]
    tool_messages = [item for item in follow_up if item.get("role") == "tool"]
    assert tool_messages
    assert tool_messages[0]["content"].startswith("Error:")
    assert (repo / "app" / "calc.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_text_reply_in_reproduce_is_nudged_until_submit(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    out = tmp_path / "run-repro-nudge"
    client = FakeClient([
        text_response("I think VALUE is still 1.", finish_reason="length", completion=4096),
        tool_response(ToolCall("r1", "submit_repro", _repro_args())),
        tool_response(ToolCall("e1", "edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"})),
        tool_response(ToolCall("s1", "submit_patch", {})),
    ])
    req = ResolveRequest(issue="VALUE should be 2", base_sha=sha, profile=profile, view=VIEW_LOCAL)
    with open_workspace(repo, sha, profile, out=out) as work:
        result = resolve(req, work, client, model="scripted", checks=FakeChecks(), budget=SharedBudget(profile.budget))
    assert result.status == "VERIFIED", result.reason
    nudge = client.calls[1]["messages"][-1]
    assert nudge["role"] == "user"
    assert "Call submit_repro" in nudge["content"]
    assert "output limit" in nudge["content"]
    events = [item["name"] for item in json.loads((out / "manifest.json").read_text(encoding="utf-8"))["events"]]
    assert "repro_nudge" in events
    loops = [
        json.loads(line)
        for line in (out / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("event") == "model_loop"
    ]
    assert loops[0]["phase"] == "REPRODUCE"
    assert loops[0]["termination"] == "completed"
    assert loops[0]["final_answer"] == "I think VALUE is still 1."
    assert loops[0]["finish_reason"] == "length"
    assert loops[0]["output_capped"] is True
    assert loops[1]["termination"] == "submitted"


def test_reproduce_nudges_submit_when_budget_runs_low(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = _profile_with(model_calls=8)
    out = tmp_path / "run-repro-budget-nudge"
    client = FakeClient([
        tool_response(ToolCall("r1", "read_file", {"path": "app/calc.py"})),
        tool_response(ToolCall("r2", "read_file", {"path": "tests/test_calc.py"})),
        tool_response(ToolCall("r3", "list_files", {"path": "tests"})),
        tool_response(ToolCall("s1", "submit_repro", _repro_args())),
        tool_response(ToolCall("e1", "edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"})),
        tool_response(ToolCall("s2", "submit_patch", {})),
    ])
    req = ResolveRequest(issue="VALUE should be 2", base_sha=sha, profile=profile, view=VIEW_LOCAL)
    with open_workspace(repo, sha, profile, out=out) as work:
        result = resolve(req, work, client, model="scripted", checks=FakeChecks(), budget=SharedBudget(profile.budget))
    assert result.status == "VERIFIED", result.reason
    first = client.calls[0]["messages"]
    assert not any(
        item.get("role") == "user" and "budget is running low" in str(item.get("content") or "")
        for item in first
    )
    nudged = client.calls[2]["messages"]
    nudge_texts = [
        str(item.get("content") or "")
        for item in nudged
        if item.get("role") == "user" and "budget is running low" in str(item.get("content") or "")
    ]
    assert len(nudge_texts) == 1
    assert "submit_repro" in nudge_texts[0]
    later = client.calls[3]["messages"]
    later_nudges = [
        item
        for item in later
        if item.get("role") == "user" and "budget is running low" in str(item.get("content") or "")
    ]
    assert len(later_nudges) == 1
    events = [item["name"] for item in json.loads((out / "manifest.json").read_text(encoding="utf-8"))["events"]]
    assert "repro_budget_nudge" in events


def test_repeated_reproduce_text_stops_when_budget_ends(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = _profile_with(model_calls=2)
    out = tmp_path / "run-repro-text-budget"
    client = FakeClient([
        text_response("still looking"),
        text_response("still looking"),
    ])
    req = ResolveRequest(issue="VALUE should be 2", base_sha=sha, profile=profile, view=VIEW_LOCAL)
    with open_workspace(repo, sha, profile, out=out) as work:
        result = resolve(req, work, client, model="scripted", checks=FakeChecks(), budget=SharedBudget(profile.budget))
    assert result.status == "NEEDS_HUMAN"
    assert result.reason == "BUDGET_EXHAUSTED"
    assert len(client.calls) == 2
    report = (out / "report.md").read_text(encoding="utf-8")
    assert "## Last reproduce reply" in report
    assert "still looking" in report
    assert "finish_reason: stop" in report


class _RecordingReporter:
    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []

    def stage(self, name: str, detail: str = "") -> None:
        self.events.append(("stage", name, detail))

    def note(self, text: str) -> None:
        self.events.append(("note", text))

    def tool(self, step: int, name: str, args: dict[str, Any], result: str) -> None:
        self.events.append(("tool", step, name, args, result))


def test_resolve_logs_key_path_nodes(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    out = tmp_path / "run-progress"
    client = FakeClient([
        tool_response(ToolCall("r1", "submit_repro", _repro_args())),
        tool_response(ToolCall("e1", "edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"})),
        tool_response(ToolCall("s1", "submit_patch", {})),
    ])
    reporter = _RecordingReporter()
    req = ResolveRequest(issue="VALUE should be 2", base_sha=sha, profile=profile, view=VIEW_LOCAL)
    with open_workspace(repo, sha, profile, out=out) as work:
        result = resolve(
            req, work, client, model="scripted", checks=FakeChecks(),
            budget=SharedBudget(profile.budget), progress=reporter,
        )
    assert result.status == "VERIFIED"
    stages = [event[1] for event in reporter.events if event[0] == "stage"]
    assert stages == ["PREPARE", "REPRODUCE", "REPAIR", "VERIFY", "done"]
    notes = [event[1] for event in reporter.events if event[0] == "note"]
    assert any(note.startswith("baseline collected=") for note in notes)
    assert "reproduction frozen" in notes
    assert any(note.startswith("candidate saved") for note in notes)
    tools = [event[2] for event in reporter.events if event[0] == "tool"]
    assert "submit_repro" in tools
    assert "edit_file" in tools
    assert "submit_patch" in tools
