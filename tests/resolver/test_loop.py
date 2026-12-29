"""Shared loop extraction and legacy run_agent contract."""

from __future__ import annotations

from agent.loop import LEGACY_RESULT_KEYS, SYSTEM_PROMPT, run_agent, run_loop
from agent.tools.schema import TOOLS
from fakes import FakeClient, Response, ToolCall, text_response, tool_response


def test_legacy_run_agent_contract() -> None:
    client = FakeClient([
        tool_response(
            ToolCall("c1", "read_file", {"path": "app/calc.py"}),
            ToolCall("c2", "list_files", {"path": "."}),
        ),
        Response("", tool_calls=[ToolCall("c3", "read_file", "{")]),
        text_response("all done"),
    ])
    result = run_agent(
        client=client,
        issue="Expired JWT returns 500",
        repo_path="/tmp/repo",
        test_command="pytest -q",
        model="fake-model",
        max_steps=5,
    )
    assert tuple(result) == LEGACY_RESULT_KEYS
    assert set(result) == set(LEGACY_RESULT_KEYS)
    first = client.calls[0]
    assert first["messages"][0]["content"] == SYSTEM_PROMPT
    assert first["messages"][1]["content"] == "Fix this issue:\n\nExpired JWT returns 500"
    assert first["tool_choice"] == "auto"
    assert [item["function"]["name"] for item in first["tools"]] == [
        item["function"]["name"] for item in TOOLS
    ]
    assert result["final_answer"] == "all done"
    assert result["termination"] == "completed"
    assert result["file_reads"] == 2
    assert result["tool_call_count"] == 3
    assert result["trajectory"][2]["result"].startswith("Error: invalid tool arguments:")
    assert result["latency"] >= 0
    assert "status" not in result


def test_legacy_max_steps_and_missing_usage() -> None:
    client = FakeClient([
        Response("still working", usage=False, tool_calls=[ToolCall("c1", "list_files", {})]),
        Response("still working", usage=False, tool_calls=[ToolCall("c2", "list_files", {})]),
    ])
    result = run_agent(
        client=client,
        issue="bug",
        repo_path="/tmp/repo",
        test_command="pytest -q",
        max_steps=2,
    )
    assert result["termination"] == "max_steps"
    assert result["steps"] == 2
    assert result["tokens"] == 0


def test_run_loop_stops_after_submit_and_skips_rest() -> None:
    seen: list[str] = []

    def dispatch(name: str, args: dict) -> dict:
        seen.append(name)
        if name == "submit_repro":
            return {"text": "reproduction submitted", "stop": True, "skip_rest": True}
        return {"text": "edited"}

    client = FakeClient([
        tool_response(
            ToolCall("c1", "submit_repro", {"source": "x"}),
            ToolCall("c2", "edit_file", {"path": "app/calc.py"}),
        )
    ])
    result = run_loop(
        client=client,
        model="fake",
        messages=[{"role": "user", "content": "go"}],
        tool_schemas=[],
        dispatch=dispatch,
        max_steps=2,
        stop_condition=lambda: "submitted" if "submit_repro" in seen else None,
    )
    assert seen == ["submit_repro"]
    assert result["trajectory"][1]["result"] == "skipped_after_submit"
    assert result["termination"] == "submitted"


def test_run_loop_stops_when_dispatch_asks_even_if_stop_condition_is_silent() -> None:
    seen: list[str] = []

    def dispatch(name: str, args: dict) -> dict:
        seen.append(name)
        if name == "submit_repro":
            return {"text": "Error: invalid reproduction: bad id", "stop": True, "skip_rest": True}
        return {"text": "read"}

    client = FakeClient([
        tool_response(
            ToolCall("c1", "submit_repro", {"source": "x"}),
            ToolCall("c2", "read_file", {"path": "app/calc.py"}),
        ),
        tool_response(ToolCall("c3", "list_files", {"path": "."})),
    ])
    result = run_loop(
        client=client,
        model="fake",
        messages=[{"role": "user", "content": "go"}],
        tool_schemas=[],
        dispatch=dispatch,
        max_steps=2,
        stop_condition=lambda: None,
    )
    assert seen == ["submit_repro"]
    assert len(client.calls) == 1
    assert result["trajectory"][1]["result"] == "skipped_after_submit"
    assert result["termination"] == "submitted"


def test_non_legacy_invalid_json_keeps_unparsed_arguments() -> None:
    def dispatch(name: str, args: dict) -> str:
        return "should not run"

    client = FakeClient([
        tool_response(ToolCall("c1", "read_file", "{")),
        text_response("stopped"),
    ])
    result = run_loop(
        client=client,
        model="fake",
        messages=[{"role": "user", "content": "go"}],
        tool_schemas=[],
        dispatch=dispatch,
        max_steps=2,
        legacy_tool_errors=False,
    )
    assert result["trajectory"][0]["arguments"] == {"_unparsed": "{"}
    assert result["trajectory"][0]["result"].startswith("Error: invalid tool arguments:")
    assert result["termination"] == "completed"
    assert result["finish_reason"] == "stop"
    assert result["output_capped"] is False


def test_run_loop_records_length_finish_and_output_cap() -> None:
    client = FakeClient([
        text_response("cut off", finish_reason="length", completion=4096),
    ])
    result = run_loop(
        client=client,
        model="fake",
        messages=[{"role": "user", "content": "go"}],
        tool_schemas=[],
        dispatch=lambda name, args: "unused",
        max_steps=1,
        legacy_tool_errors=False,
    )
    assert result["final_answer"] == "cut off"
    assert result["finish_reason"] == "length"
    assert result["output_capped"] is True
    assert "finish_reason" not in LEGACY_RESULT_KEYS
