"""Pure verifier decisions on handwritten structured results."""

from __future__ import annotations

import pytest

from resolver.contracts import (
    CheckResult,
    FailureMarker,
    LintFinding,
    NodeReport,
    PhaseRecord,
    ReproSpec,
)
from resolver.verify import (
    ReproInvalid,
    compare_lint,
    compare_regression,
    compare_repro,
    decide,
    validate_repro,
)

TARGET = "tests/_resolver/test_repro.py::test_sum_contract"
CONTROL = "tests/_resolver/test_repro.py::test_control"
AVG = "tests/test_calculator.py::test_average_basic"
SUM = "tests/test_calculator.py::test_sum_range_is_not_exclusive_end"


def _phase(outcome: str, **kwargs) -> PhaseRecord:
    return PhaseRecord(outcome=outcome, **kwargs)


def _report(
    nodeid: str,
    status: str,
    *,
    message: str = "",
    exc_type: str = "AssertionError",
    line: int = 8,
    file: str = "tests/_resolver/test_repro.py",
) -> NodeReport:
    if status == "PASS":
        return NodeReport(
            nodeid=nodeid,
            setup=_phase("passed"),
            call=_phase("passed"),
            teardown=_phase("passed"),
        )
    if status == "SKIP":
        return NodeReport(
            nodeid=nodeid,
            setup=_phase("passed"),
            call=_phase("skipped", message=message or "skipped"),
            teardown=_phase("passed"),
        )
    if status == "ERROR":
        return NodeReport(
            nodeid=nodeid,
            setup=_phase("failed", type="RuntimeError", message=message or "setup boom"),
            call=None,
            teardown=None,
        )
    return NodeReport(
        nodeid=nodeid,
        setup=_phase("passed"),
        call=_phase("failed", type=exc_type, message=message, line=line, file=file),
        teardown=_phase("passed"),
    )


def _result(reports: list[NodeReport], *, kind: str = "repro", complete: bool = True, **kwargs) -> CheckResult:
    nodes = {}
    failures = {}
    fingerprints = {}
    for report in reports:
        if report.setup.outcome == "failed":
            status = "ERROR"
        elif report.call and report.call.outcome == "skipped":
            status = "SKIP"
        elif report.call and report.call.outcome == "failed":
            status = "FAIL" if report.call.type == "AssertionError" else "ERROR"
        else:
            status = "PASS"
        nodes[report.nodeid] = status
        if status != "PASS":
            phase = "setup" if status == "ERROR" and report.setup.outcome == "failed" else "call"
            record = report.setup if phase == "setup" else report.call
            fingerprint = f"{phase}|{record.type or ''}|{record.file or ''}|{record.message or ''}"
            failures[report.nodeid] = fingerprint
            fingerprints[report.nodeid] = fingerprint
    return CheckResult(
        nodes=nodes,
        failures=failures,
        lint=kwargs.get("lint", ()),
        complete=complete,
        collected=tuple(report.nodeid for report in reports),
        reports=tuple(reports),
        collection_errors=kwargs.get("collection_errors", ()),
        exit_code=kwargs.get("exit_code", 1 if failures else 0),
        error=kwargs.get("error"),
        kind=kind,
        fingerprints=fingerprints,
        lint_configured=kwargs.get("lint_configured", True),
    )


def _spec(**kwargs) -> ReproSpec:
    payload = {
        "source": "def test_sum_contract():\n    assert 10 == 15, 'sum_1_to_5'\n",
        "targets": (TARGET,),
        "controls": (),
        "evidence": {TARGET: "issue expects 15"},
        "markers": {
            TARGET: FailureMarker(
                phase="call",
                type="AssertionError",
                message="sum_1_to_5",
                line=8,
                file="test_repro.py",
            )
        },
    }
    payload.update(kwargs)
    return ReproSpec(**payload)


def _failing_baseline() -> CheckResult:
    return _result(
        [
            _report(
                TARGET,
                "FAIL",
                message="sum_1_to_5\nassert 10 == 15",
                line=8,
            )
        ]
    )


class TestValidateRepro:
    @pytest.mark.parametrize(
        "spec",
        [
            _spec(targets=()),
            _spec(targets=(TARGET,), controls=(TARGET,)),
            _spec(evidence={}),
            _spec(),
        ],
    )
    def test_invalid_specs(self, spec: ReproSpec) -> None:
        before = _failing_baseline()
        if spec.evidence.get(TARGET) and spec.targets == (TARGET,) and not spec.controls:
            before = _result(
                [
                    _report(TARGET, "FAIL", message="sum_1_to_5"),
                    _report("tests/_resolver/test_repro.py::test_extra", "PASS"),
                ]
            )
        with pytest.raises(ReproInvalid):
            validate_repro(spec, before)

    @pytest.mark.parametrize(
        "before",
        [
            _result([_report(TARGET, "ERROR", message="import failed")]),
            _result(
                [
                    NodeReport(
                        nodeid=TARGET,
                        setup=_phase("failed", type="RuntimeError", message="setup"),
                    )
                ]
            ),
            _result([_report(TARGET, "SKIP")]),
            _result([_report(TARGET, "FAIL", message="boom", exc_type="RuntimeError")]),
            _result([_report(TARGET, "PASS")]),
        ],
    )
    def test_does_not_freeze_unconfirmed_failures(self, before: CheckResult) -> None:
        with pytest.raises(ReproInvalid):
            validate_repro(_spec(), before)

    def test_freezes_confirmed_call_assertion(self) -> None:
        proof = validate_repro(_spec(), _failing_baseline())
        assert proof.source_sha256
        assert TARGET in proof.failures
        assert proof.failures[TARGET].type == "AssertionError"


class TestCompare:
    def test_repro_still_fails(self) -> None:
        proof = validate_repro(_spec(), _failing_baseline())
        after = _result([_report(TARGET, "FAIL", message="sum_1_to_5\nassert 14 == 15")])
        delta = compare_repro(proof, _failing_baseline(), after)
        assert delta.outcome == "FAIL"
        assert delta.reason == "REPRO_STILL_FAILS"
        assert delta.details["failed"][0]["nodeid"] == TARGET

    def test_pass_to_skip_is_regression(self) -> None:
        before = _result(
            [_report(SUM, "FAIL", message="old", file="tests/test_calculator.py"), _report(AVG, "PASS")],
            kind="regression",
        )
        after = _result(
            [_report(SUM, "PASS"), _report(AVG, "SKIP")],
            kind="regression",
        )
        delta = compare_regression(before, after)
        assert delta.outcome == "FAIL"
        assert delta.reason == "NEW_REGRESSION"
        changes = delta.details["changes"]
        assert {"nodeid": AVG, "before": "PASS", "after": "SKIP"} in changes

    def test_old_fail_same_or_improved_passes(self) -> None:
        before = _result(
            [_report(SUM, "FAIL", message="assert 10 != 10", file="tests/test_calculator.py")],
            kind="regression",
        )
        same = _result(
            [_report(SUM, "FAIL", message="assert 10 != 10", file="tests/test_calculator.py")],
            kind="regression",
        )
        improved = _result([_report(SUM, "PASS")], kind="regression")
        assert compare_regression(before, same).outcome == "PASS"
        assert compare_regression(before, improved).outcome == "PASS"

    def test_old_fail_address_noise_is_same_fingerprint(self) -> None:
        before = _result(
            [
                _report(
                    SUM,
                    "FAIL",
                    message="assert False is True + where False = <function digital_only at 0xaaa>([])",
                    file="tests/test_calculator.py",
                )
            ],
            kind="regression",
        )
        after = _result(
            [
                _report(
                    SUM,
                    "FAIL",
                    message="assert False is True + where False = <function digital_only at 0xbbb>([])",
                    file="tests/test_calculator.py",
                )
            ],
            kind="regression",
        )
        from resolver.checks import fingerprint_for

        before_fp = fingerprint_for(before.reports[0])
        after_fp = fingerprint_for(after.reports[0])
        assert before_fp == after_fp
        before = CheckResult(
            nodes=dict(before.nodes),
            failures={SUM: before_fp},
            lint=(),
            complete=True,
            collected=before.collected,
            reports=before.reports,
            kind="regression",
            fingerprints={SUM: before_fp},
        )
        after = CheckResult(
            nodes=dict(after.nodes),
            failures={SUM: after_fp},
            lint=(),
            complete=True,
            collected=after.collected,
            reports=after.reports,
            kind="regression",
            fingerprints={SUM: after_fp},
        )
        assert compare_regression(before, after).outcome == "PASS"

    def test_old_fail_changed_reason_is_review(self) -> None:
        before = _result(
            [_report(SUM, "FAIL", message="assert 10 != 10", file="tests/test_calculator.py")],
            kind="regression",
        )
        after = _result(
            [_report(SUM, "FAIL", message="different", file="tests/test_calculator.py")],
            kind="regression",
        )
        delta = compare_regression(before, after)
        assert delta.outcome == "REVIEW"

    def test_lint_line_drift_and_count_increase(self) -> None:
        finding = LintFinding(
            path="app/calculator.py",
            code="F401",
            message="unused import",
            line=1,
            column=1,
            anchor="import os",
        )
        drifted = LintFinding(
            path="app/calculator.py",
            code="F401",
            message="unused import",
            line=4,
            column=1,
            anchor="import os",
        )
        doubled = LintFinding(
            path="app/calculator.py",
            code="F401",
            message="unused import",
            line=8,
            column=1,
            anchor="import sys",
        )
        before = CheckResult(nodes={}, failures={}, lint=(finding,), complete=True, kind="lint")
        drift = CheckResult(nodes={}, failures={}, lint=(drifted,), complete=True, kind="lint")
        extra = CheckResult(
            nodes={}, failures={}, lint=(finding, doubled), complete=True, kind="lint"
        )
        assert compare_lint(before, drift).outcome == "PASS"
        failed = compare_lint(before, extra)
        assert failed.outcome == "FAIL"
        assert failed.reason == "NEW_LINT"

    def test_unconfigured_lint_and_missing_report(self) -> None:
        skipped = CheckResult(
            nodes={},
            failures={},
            lint=(),
            complete=True,
            kind="lint",
            lint_configured=False,
        )
        assert compare_lint(skipped, skipped).reason == "NOT_CONFIGURED"
        missing = CheckResult(
            nodes={},
            failures={},
            lint=(),
            complete=False,
            kind="lint",
            error="ruff report missing",
        )
        configured = CheckResult(nodes={}, failures={}, lint=(), complete=True, kind="lint")
        assert compare_lint(configured, missing).outcome == "ERROR"

    def test_fail_beats_review(self) -> None:
        fail = compare_regression(
            _result([_report(AVG, "PASS")], kind="regression"),
            _result([_report(AVG, "SKIP")], kind="regression"),
        )
        review = compare_regression(
            _result(
                [_report(SUM, "FAIL", message="a", file="tests/test_calculator.py")],
                kind="regression",
            ),
            _result(
                [_report(SUM, "FAIL", message="b", file="tests/test_calculator.py")],
                kind="regression",
            ),
        )
        merged = decide(fail, review)
        assert merged.outcome == "FAIL"
        assert merged.reason == "NEW_REGRESSION"
