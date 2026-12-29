"""Scripted OpenAI-style clients and check collectors for resolver tests."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from resolver.contracts import (
    CheckResult,
    CollectedChecks,
    LintFinding,
    NodeReport,
    PhaseRecord,
    ReproSpec,
)


class _Usage:
    def __init__(self, prompt: int = 10, completion: int = 5) -> None:
        self.prompt_tokens = prompt
        self.completion_tokens = completion


class _Function:
    def __init__(self, name: str, arguments: str) -> None:
        self.name = name
        self.arguments = arguments


class ToolCall:
    def __init__(self, call_id: str, name: str, arguments: dict[str, Any] | str) -> None:
        self.id = call_id
        payload = arguments if isinstance(arguments, str) else json.dumps(arguments)
        self.function = _Function(name, payload)

    def model_dump(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "function",
            "function": {"name": self.function.name, "arguments": self.function.arguments},
        }


class _Message:
    def __init__(self, content: str, tool_calls: list | None = None) -> None:
        self.content = content
        self.tool_calls = tool_calls


class _Choice:
    def __init__(self, content: str, tool_calls: list | None = None, finish_reason: str | None = None) -> None:
        self.message = _Message(content, tool_calls)
        self.finish_reason = finish_reason if finish_reason is not None else ("tool_calls" if tool_calls else "stop")


class Response:
    def __init__(
        self,
        content: str = "",
        *,
        prompt: int | None = 10,
        completion: int | None = 5,
        tool_calls: list | None = None,
        usage: bool = True,
        finish_reason: str | None = None,
    ) -> None:
        self.choices = [_Choice(content, tool_calls, finish_reason)]
        self.usage = _Usage(prompt or 0, completion or 0) if usage else None
        if usage and prompt is None:
            self.usage.prompt_tokens = None
        if usage and completion is None:
            self.usage.completion_tokens = None


class FakeClient:
    def __init__(self, responses: list[Response]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.chat = MagicMock()
        self.chat.completions.create.side_effect = self._create

    def _create(self, **kwargs: Any) -> Response:
        self.calls.append(copy.deepcopy(kwargs))
        if not self._responses:
            raise AssertionError(f"unexpected LLM call: {kwargs}")
        return self._responses.pop(0)

    def with_options(self, **kwargs: Any) -> "FakeClient":
        return self


def tool_response(*calls: ToolCall, content: str = "") -> Response:
    return Response(content, tool_calls=list(calls))


def text_response(content: str, *, finish_reason: str | None = None, completion: int | None = 5) -> Response:
    return Response(content, finish_reason=finish_reason, completion=completion)


def _phase(outcome: str, **kwargs: Any) -> PhaseRecord:
    return PhaseRecord(outcome=outcome, **kwargs)


def node(nodeid: str, status: str, message: str = "boom") -> NodeReport:
    if status == "PASS":
        return NodeReport(nodeid, _phase("passed"), _phase("passed"), _phase("passed"))
    return NodeReport(
        nodeid,
        _phase("passed"),
        _phase("failed", type="AssertionError", message=message, line=4, file="test_repro.py"),
        _phase("passed"),
    )


def check_from_nodes(reports: list[NodeReport], *, kind: str) -> CheckResult:
    nodes = {}
    failures = {}
    fingerprints = {}
    for report in reports:
        status = "FAIL" if report.call and report.call.outcome == "failed" else "PASS"
        nodes[report.nodeid] = status
        if status != "PASS" and report.call is not None:
            fingerprint = f"call|{report.call.type}|{report.call.file}|{report.call.message}"
            failures[report.nodeid] = fingerprint
            fingerprints[report.nodeid] = fingerprint
    return CheckResult(
        nodes=nodes,
        failures=failures,
        lint=(),
        complete=True,
        collected=tuple(item.nodeid for item in reports),
        reports=tuple(reports),
        exit_code=1 if failures else 0,
        kind=kind,
        fingerprints=fingerprints,
        lint_configured=kind != "lint",
    )


class FakeChecks:
    """Deterministic collector that inspects files instead of starting Docker."""

    def __init__(self, profile=None, *, image_id: str = "fake-image", **kwargs) -> None:
        self.profile = profile
        self.image_id = image_id
        self.invocations: list[str] = []
        self.kwargs = kwargs

    def run_regression(self, source: Path) -> CheckResult:
        self.invocations.append("regression")
        calc = (source / "app" / "calc.py").read_text(encoding="utf-8")
        status = "PASS" if "VALUE = 2" in calc or "VALUE = 1" in calc else "FAIL"
        if "BREAK" in calc:
            status = "FAIL"
        return check_from_nodes([node("tests/test_calc.py::test_ok", status, "reg")], kind="regression")

    def run_lint(self, source: Path) -> CheckResult:
        self.invocations.append("lint")
        calc = (source / "app" / "calc.py").read_text(encoding="utf-8")
        lint = ()
        if "LINTME" in calc:
            lint = (LintFinding(path="app/calc.py", code="F401", message="unused", line=1, column=1, anchor="LINTME"),)
        return CheckResult(nodes={}, failures={}, lint=lint, complete=True, kind="lint", lint_configured=True)

    def run_repro(self, source: Path, spec: ReproSpec) -> CheckResult:
        self.invocations.append("repro")
        calc = (source / "app" / "calc.py").read_text(encoding="utf-8")
        reports = []
        for nodeid in list(spec.targets) + list(spec.controls):
            marker = spec.markers.get(nodeid)
            message = marker.message if marker is not None else "boom"
            if nodeid in spec.controls:
                reports.append(node(nodeid, "PASS"))
                continue
            status = "PASS" if "VALUE = 2" in calc else "FAIL"
            reports.append(node(nodeid, status, message or "boom"))
        return check_from_nodes(reports, kind="repro")

    def collect(self, source: Path, proof, *, include_repro: bool = True) -> CollectedChecks:
        spec = proof.spec if hasattr(proof, "spec") else proof
        repro = self.run_repro(source, spec) if include_repro and spec is not None else check_from_nodes([], kind="repro")
        return CollectedChecks(repro=repro, regression=self.run_regression(source), lint=self.run_lint(source))
