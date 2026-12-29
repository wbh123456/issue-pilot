"""Mechanical compaction of resolver tool history."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from agent.loop import run_loop
from resolver.budget import SharedBudget, estimate_tokens
from resolver.context import (
    COMPACT_SOFT_CAP,
    COMPACT_WORKING_SET_TOKENS,
    COMPACT_WORKING_SET_WINDOWS,
    compact_messages,
)
from resolver.contracts import VIEW_LOCAL, Budget, ResolveRequest, load_profile
from resolver.controller import resolve
from resolver.workspace import open_workspace, resolve_base
from fakes import FakeChecks, FakeClient, ToolCall, text_response, tool_response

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
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    for relative, content in (extra or {}).items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    return repo


def _assistant(call_id: str, name: str, arguments: dict) -> dict:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
    }


def _tool(call_id: str, content: str) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def _read_body(path: str, marker: str, size: int) -> str:
    payload = marker + ("x" * max(0, size - len(marker)))
    return f"{path} lines 1-1 of 1\n     1|{payload}"


def test_duplicate_tool_results_stub_the_older_copy_immediately() -> None:
    body = _read_body("app/calc.py", "VALUE = 1", 40)
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "issue"},
        _assistant("c1", "read_file", {"path": "app/calc.py"}),
        _tool("c1", body),
        _assistant("c2", "read_file", {"path": "app/calc.py"}),
        _tool("c2", body),
    ]
    compact_messages(messages, [])
    assert messages[3]["content"].startswith("[compacted read_file app/calc.py")
    assert "read again only if" in messages[3]["content"]
    assert messages[5]["content"] == body
    assert estimate_tokens(messages, []) < COMPACT_SOFT_CAP


def _budget(*, spent: int, calls: int, last_prompt: int = 0, total: int = 200_000) -> SharedBudget:
    budget = SharedBudget(
        Budget(
            model_calls=24,
            total_tokens=total,
            wall_seconds=900,
            command_seconds=60,
            repro_submissions=2,
            patch_attempts=2,
        )
    )
    budget.tokens = spent
    budget.model_calls = calls
    budget.last_prompt_tokens = last_prompt
    return budget


def _unique_reads(size: int = 4_000) -> tuple[list[dict], str, str]:
    first = _read_body("app/a.py", "AAA", size)
    second = _read_body("app/b.py", "BBB", size)
    messages = [
        {"role": "user", "content": "issue"},
        _assistant("c1", "read_file", {"path": "app/a.py"}),
        _tool("c1", first),
        _assistant("c2", "read_file", {"path": "app/b.py"}),
        _tool("c2", second),
    ]
    return messages, first, second


def test_unique_old_reads_stay_full_under_soft_cap() -> None:
    messages, first, second = _unique_reads(80)
    compact_messages(messages, [])
    assert messages[2]["content"] == first
    assert messages[4]["content"] == second


def test_unique_old_reads_stay_full_when_remaining_budget_can_fund_calls() -> None:
    messages, first, second = _unique_reads()
    assert estimate_tokens(messages, []) < COMPACT_SOFT_CAP
    compact_messages(messages, [], _budget(spent=10_000, calls=2))
    assert messages[2]["content"] == first
    assert messages[4]["content"] == second


def _many_unique_reads(count: int, size: int = 400) -> tuple[list[dict], list[str]]:
    messages: list[dict] = [{"role": "user", "content": "issue"}]
    bodies: list[str] = []
    for index in range(count):
        path = f"app/f{index}.py"
        body = _read_body(path, f"MARK{index}", size)
        call_id = f"c{index}"
        messages.append(_assistant(call_id, "read_file", {"path": path}))
        messages.append(_tool(call_id, body))
        bodies.append(body)
    return messages, bodies


def test_tight_remaining_budget_keeps_working_set_and_stubs_older_reads() -> None:
    messages, bodies = _many_unique_reads(COMPACT_WORKING_SET_WINDOWS + 1, 2_000)
    estimate = estimate_tokens(messages, [])
    assert estimate < COMPACT_SOFT_CAP
    assert 190_000 + estimate * (24 - 20) > 200_000
    compact_messages(messages, [], _budget(spent=190_000, calls=20))
    assert messages[2]["content"].startswith("[compacted read_file app/f0.py")
    for offset, body in enumerate(bodies[1:], start=1):
        assert messages[2 + offset * 2]["content"] == body


def test_working_set_keeps_recent_windows_when_over_soft_cap() -> None:
    messages, bodies = _many_unique_reads(28, 7_500)
    assert estimate_tokens(messages, []) > COMPACT_SOFT_CAP
    compact_messages(messages, [])
    assert messages[2]["content"].startswith("[compacted read_file app/f0.py")
    kept_from = 28 - COMPACT_WORKING_SET_WINDOWS
    for offset, body in enumerate(bodies):
        content = messages[2 + offset * 2]["content"]
        if offset < kept_from:
            assert content.startswith("[compacted read_file")
        else:
            assert content == body


def test_working_set_treats_ranges_as_separate_windows() -> None:
    first = _read_body("app/main.py", "HEAD", 200)
    second = "app/main.py lines 101-120 of 120\n   101|TAIL"
    latest = _read_body("app/other.py", "NEW", 200)
    messages = [
        {"role": "user", "content": "issue"},
        _assistant("c1", "read_file", {"path": "app/main.py"}),
        _tool("c1", first),
        _assistant("c2", "read_file", {"path": "app/main.py", "offset": 101}),
        _tool("c2", second),
        _assistant("c3", "read_file", {"path": "app/other.py"}),
        _tool("c3", latest),
    ]
    compact_messages(messages, [], _budget(spent=190_000, calls=20))
    assert messages[2]["content"] == first
    assert messages[4]["content"] == second
    assert messages[6]["content"] == latest


def test_working_set_token_cap_drops_oldest_window_first() -> None:
    huge = COMPACT_WORKING_SET_TOKENS * 4
    messages, bodies = _many_unique_reads(3, huge)
    compact_messages(messages, [], _budget(spent=190_000, calls=20))
    assert messages[2]["content"].startswith("[compacted read_file app/f0.py")
    assert messages[6]["content"] == bodies[2]


def test_last_prompt_tokens_can_trigger_compaction_when_estimate_is_low() -> None:
    messages, first, second = _unique_reads(80)
    estimate = estimate_tokens(messages, [])
    assert estimate < COMPACT_SOFT_CAP
    # chars/4 can under-count the billed prompt; remaining calls cannot fund another
    # request as large as the last actual prompt.
    compact_messages(
        messages,
        [],
        _budget(spent=170_000, calls=18, last_prompt=12_000),
    )
    assert estimate * (24 - 18) + 170_000 <= 200_000
    assert messages[2]["content"] == first
    assert messages[4]["content"] == second


def test_last_prompt_tokens_stub_reads_outside_working_set() -> None:
    messages, bodies = _many_unique_reads(COMPACT_WORKING_SET_WINDOWS + 1, 80)
    estimate = estimate_tokens(messages, [])
    assert estimate < COMPACT_SOFT_CAP
    compact_messages(
        messages,
        [],
        _budget(spent=170_000, calls=18, last_prompt=12_000),
    )
    assert messages[2]["content"].startswith("[compacted read_file app/f0.py")
    assert messages[-1]["content"] == bodies[-1]


def test_new_phase_ignores_previous_phase_last_prompt(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    out = tmp_path / "run-phase-reset"
    client = FakeClient([
        tool_response(ToolCall("r1", "read_file", {"path": "app/calc.py"})),
        tool_response(ToolCall("r2", "read_file", {"path": "tests/test_calc.py"})),
        tool_response(ToolCall("s1", "submit_repro", {
            "source": "def test_value():\n    from app.calc import VALUE\n    assert VALUE == 2, 'value_is_two'\n",
            "targets": ["tests/_resolver/test_repro.py::test_value"],
            "controls": [],
            "evidence": {"tests/_resolver/test_repro.py::test_value": "VALUE should be 2"},
            "markers": {"tests/_resolver/test_repro.py::test_value": {"message": "value_is_two"}},
        })),
        tool_response(ToolCall("e1", "read_file", {"path": "app/calc.py"})),
        tool_response(ToolCall("e2", "read_file", {"path": "app/__init__.py"})),
        tool_response(ToolCall("e3", "edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"})),
        tool_response(ToolCall("s2", "submit_patch", {})),
    ])
    req = ResolveRequest(issue="VALUE should be 2", base_sha=sha, profile=profile, view=VIEW_LOCAL)
    budget = SharedBudget(profile.budget)
    budget.last_prompt_tokens = 50_000
    budget.tokens = 10_000
    with open_workspace(repo, sha, profile, out=out) as work:
        result = resolve(req, work, client, model="scripted", checks=FakeChecks(), budget=budget)
    assert result.status == "VERIFIED", result.reason
    repair_reads = [item["content"] for item in client.calls[5]["messages"] if item.get("role") == "tool"]
    assert "     1|VALUE = 1" in repair_reads[0]
    assert not repair_reads[0].startswith("[compacted")


def test_over_soft_cap_stubs_oldest_read_file_before_older_test_logs() -> None:
    old_tests = "executed: public suite\n" + ("FAIL node\n" * 8000)
    latest_tests = "executed: public suite\nLATEST_PUBLIC_LOG"
    old_read = _read_body("app/old.py", "OLDREAD", 90_000)
    mid_read = _read_body("app/mid.py", "MIDREAD", 90_000)
    latest = _read_body("app/new.py", "NEWREAD", 200)
    messages = [
        {"role": "user", "content": "issue"},
        _assistant("t1", "run_tests", {"selector": "public"}),
        _tool("t1", old_tests),
        _assistant("r1", "read_file", {"path": "app/old.py"}),
        _tool("r1", old_read),
        _assistant("r2", "read_file", {"path": "app/mid.py"}),
        _tool("r2", mid_read),
        _assistant("t2", "run_tests", {"selector": "public"}),
        _tool("t2", latest_tests),
        _assistant("r3", "read_file", {"path": "app/new.py"}),
        _tool("r3", latest),
    ]
    assert estimate_tokens(messages, []) > COMPACT_SOFT_CAP
    compact_messages(messages, [])
    assert messages[4]["content"].startswith("[compacted read_file app/old.py")
    assert messages[4]["tool_call_id"] == "r1"
    assert messages[10]["content"] == latest
    assert messages[6]["content"].startswith("[compacted read_file app/mid.py")
    assert messages[8]["content"] == latest_tests
    assert estimate_tokens(messages, []) <= COMPACT_SOFT_CAP
    # File bodies are compacted before older test logs when both are eligible.
    if not messages[2]["content"].startswith("[compacted"):
        assert "FAIL node" in messages[2]["content"]


def test_list_files_and_latest_public_log_stay_full_when_compacting() -> None:
    listing = "app/\ntests/\nREADME.md"
    old_tests = "executed: public suite\nOLD_PUBLIC_FAIL"
    latest_tests = "executed: public suite\nLATEST_PUBLIC_FAIL"
    messages, bodies = _many_unique_reads(COMPACT_WORKING_SET_WINDOWS + 1, 2_000)
    messages[1:1] = [
        _assistant("l1", "list_files", {"path": "tests"}),
        _tool("l1", listing),
        _assistant("t1", "run_tests", {"selector": "public"}),
        _tool("t1", old_tests),
        _assistant("t2", "run_tests", {"selector": "public"}),
        _tool("t2", latest_tests),
    ]
    compact_messages(messages, [], _budget(spent=190_000, calls=20))
    tool_texts = [item["content"] for item in messages if item.get("role") == "tool"]
    assert listing in tool_texts
    assert latest_tests in tool_texts
    assert tool_texts[1].startswith("[compacted run_tests selector=public")
    assert bodies[0] not in tool_texts
    assert bodies[-1] in tool_texts


def test_short_errors_and_latest_turn_are_not_compacted() -> None:
    huge = _read_body("app/old.py", "OLD", 120_000)
    messages = [
        {"role": "user", "content": "issue"},
        _assistant("e1", "read_file", {"path": "missing.py"}),
        _tool("e1", "Error: file not found: missing.py"),
        _assistant("r1", "read_file", {"path": "app/old.py"}),
        _tool("r1", huge),
        _assistant("r2", "read_file", {"path": "app/new.py"}),
        _tool("r2", _read_body("app/new.py", "NEW", 120_000)),
    ]
    compact_messages(messages, [], _budget(spent=190_000, calls=20))
    assert messages[2]["content"] == "Error: file not found: missing.py"
    assert "NEW" in messages[6]["content"]
    assert not messages[6]["content"].startswith("[compacted")


def test_budget_records_last_prompt_tokens() -> None:
    budget = _budget(spent=0, calls=0)

    class _Usage:
        prompt_tokens = 1234
        completion_tokens = 10

    class _Response:
        usage = _Usage()

    budget.after_model_call(_Response(), [{"role": "user", "content": "go"}], [])
    assert budget.last_prompt_tokens == 1234


def test_prepare_messages_runs_before_budget_estimate() -> None:
    order: list[str] = []

    class Budget:
        def before_model_call(self, messages, tool_schemas) -> None:
            order.append("budget")
            compacted = [item for item in messages if item.get("role") == "tool"]
            if len(compacted) >= 2:
                assert compacted[0]["content"].startswith("[compacted")
                assert compacted[-1]["content"] == body

        def after_model_call(self, response, messages, tool_schemas) -> None:
            return None

        def request_timeout(self):
            return None

        def max_output_tokens(self):
            return None

    body = _read_body("app/calc.py", "VALUE", 40)

    def prepare(messages: list[dict]) -> None:
        order.append("prepare")
        compact_messages(messages, [])

    def dispatch(name: str, args: dict) -> str:
        return body

    client = FakeClient([
        tool_response(ToolCall("c1", "read_file", {"path": "app/calc.py"})),
        tool_response(ToolCall("c2", "read_file", {"path": "app/calc.py"})),
        text_response("done"),
    ])
    run_loop(
        client=client,
        model="fake",
        messages=[{"role": "user", "content": "go"}],
        tool_schemas=[],
        dispatch=dispatch,
        max_steps=3,
        budget=Budget(),
        prepare_messages=prepare,
        legacy_tool_errors=False,
    )
    assert order[:4] == ["prepare", "budget", "prepare", "budget"]
    third = client.calls[2]["messages"]
    tool_texts = [item["content"] for item in third if item.get("role") == "tool"]
    assert tool_texts[0].startswith("[compacted read_file")
    assert tool_texts[-1] == body


def test_resolve_compacts_model_history_but_keeps_full_trace(tmp_path: Path) -> None:
    repo = _mini_repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = load_profile(PROFILE_PATH)
    out = tmp_path / "run-compact"
    client = FakeClient([
        tool_response(ToolCall("r1", "read_file", {"path": "app/calc.py"})),
        tool_response(ToolCall("r2", "list_files", {"path": "app"})),
        tool_response(ToolCall("r3", "read_file", {"path": "app/calc.py"})),
        tool_response(ToolCall("s1", "submit_repro", {
            "source": "def test_value():\n    from app.calc import VALUE\n    assert VALUE == 2, 'value_is_two'\n",
            "targets": ["tests/_resolver/test_repro.py::test_value"],
            "controls": [],
            "evidence": {"tests/_resolver/test_repro.py::test_value": "VALUE should be 2"},
            "markers": {"tests/_resolver/test_repro.py::test_value": {"message": "value_is_two"}},
        })),
        tool_response(ToolCall("e1", "edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"})),
        tool_response(ToolCall("s2", "submit_patch", {})),
    ])
    req = ResolveRequest(issue="VALUE should be 2", base_sha=sha, profile=profile, view=VIEW_LOCAL)
    with open_workspace(repo, sha, profile, out=out) as work:
        result = resolve(req, work, client, model="scripted", checks=FakeChecks(), budget=SharedBudget(profile.budget))
    assert result.status == "VERIFIED", result.reason
    before_reread = [item["content"] for item in client.calls[2]["messages"] if item.get("role") == "tool"]
    assert "     1|VALUE = 1" in before_reread[0]
    after_reread = [item["content"] for item in client.calls[3]["messages"] if item.get("role") == "tool"]
    assert after_reread[0].startswith("[compacted read_file app/calc.py")
    assert "     1|VALUE = 1" in after_reread[-1]
    trace = (out / "trace.jsonl").read_text(encoding="utf-8")
    assert "     1|VALUE = 1" in trace
    assert "[compacted read_file" not in trace
