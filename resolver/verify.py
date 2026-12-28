"""Pure verification decisions and candidate / bundle replay."""

from __future__ import annotations

import time
from collections import Counter
from pathlib import Path
from typing import Any, Mapping

from resolver.checks import BudgetClock, CheckCollector, resolve_image_id
from resolver.contracts import (
    REPRO_RELATIVE_PATH,
    CheckResult,
    CollectedChecks,
    Delta,
    FrozenRepro,
    FailureFingerprint,
    LintFinding,
    Patch,
    ReproSpec,
    Verification,
    build_public_view,
    check_result_to_dict,
    host_status_for,
    replay_status_for,
    sha256_bytes,
    to_json_dict,
)
from resolver.workspace import Workspace, WorkspaceError, assert_sealed_view, open_workspace

_SKIP_LIKE = {"SKIP", "XFAIL"}
_FAIL_LIKE = {"FAIL", "ERROR"}


class ReproInvalid(ValueError):
    """Raised when a reproduction spec cannot be frozen."""


def _delta(outcome: str, reason: str, **details: Any) -> Delta:
    return Delta(outcome=outcome, reason=reason, details=details)  # type: ignore[arg-type]


def _require_complete(result: CheckResult, label: str) -> Delta | None:
    if result.error == "BUDGET_EXHAUSTED":
        return _delta("REVIEW", "BUDGET_EXHAUSTED", label=label)
    if not result.complete:
        return _delta("ERROR", "INCOMPLETE_EVIDENCE", label=label, error=result.error)
    return None


def _marker_matches(spec: ReproSpec, nodeid: str, result: CheckResult) -> bool:
    marker = spec.markers.get(nodeid)
    report = next((item for item in result.reports if item.nodeid == nodeid), None)
    if report is None or report.call is None:
        return False
    call = report.call
    if call.outcome != "failed":
        return False
    if (call.type or "") != "AssertionError":
        return False
    if marker is None:
        return True
    if marker.phase and marker.phase != "call":
        return False
    if marker.type and (call.type or "") != marker.type:
        return False
    if marker.message and marker.message not in str(call.message or ""):
        return False
    if marker.line is not None and call.line not in {marker.line, marker.line - 1, marker.line + 1}:
        # Observer may record 0-based or 1-based lines; accept a one-line window.
        if call.line != marker.line:
            return False
    if marker.file:
        file_text = str(call.file or "").replace("\\", "/")
        if marker.file not in file_text and not file_text.endswith(marker.file):
            return False
    return True


def validate_repro(spec: ReproSpec, before: CheckResult) -> FrozenRepro:
    blocked = _require_complete(before, "repro")
    if blocked is not None:
        raise ReproInvalid(blocked.reason)
    if not spec.targets:
        raise ReproInvalid("targets must not be empty")
    if set(spec.targets) & set(spec.controls):
        raise ReproInvalid("targets and controls overlap")
    missing_evidence = [node for node in spec.targets if not str(spec.evidence.get(node) or "").strip()]
    if missing_evidence:
        raise ReproInvalid("each target needs evidence")
    declared = set(spec.targets) | set(spec.controls)
    extra = [node for node in before.collected if node not in declared]
    if extra:
        raise ReproInvalid("undeclared tests were collected")
    if before.collection_errors:
        raise ReproInvalid("baseline reproduction collection failed")
    if not before.collected:
        raise ReproInvalid("baseline reproduction collected no tests")

    confirmed: dict[str, FailureFingerprint] = {}
    target_failures = 0
    for nodeid in spec.targets:
        status = before.nodes.get(nodeid)
        if status is None:
            raise ReproInvalid(f"target was not collected: {nodeid}")
        if status == "PASS":
            continue
        if status != "FAIL" or not _marker_matches(spec, nodeid, before):
            raise ReproInvalid(f"target did not fail as a business assertion: {nodeid}")
        fingerprint = before.fingerprints.get(nodeid) or before.failures.get(nodeid) or ""
        parts = fingerprint.split("|", 3)
        while len(parts) < 4:
            parts.append("")
        confirmed[nodeid] = FailureFingerprint(
            phase=parts[0], type=parts[1], location=parts[2], summary=parts[3]
        )
        target_failures += 1
    if target_failures == 0:
        raise ReproInvalid("no target failed on the baseline")
    for nodeid in spec.controls:
        if before.nodes.get(nodeid) != "PASS":
            raise ReproInvalid(f"control did not pass on the baseline: {nodeid}")
    source = spec.source or ""
    return FrozenRepro(
        spec=spec,
        source_sha256=sha256_bytes(source.encode("utf-8")),
        failures=confirmed,
    )


def compare_repro(proof: FrozenRepro, before: CheckResult, after: CheckResult) -> Delta:
    for label, result in (("before", before), ("after", after)):
        blocked = _require_complete(result, f"repro-{label}")
        if blocked is not None:
            return blocked
    spec = proof.spec
    details: dict[str, Any] = {"failed": [], "controls": []}
    for nodeid in spec.controls:
        if before.nodes.get(nodeid) != "PASS" or after.nodes.get(nodeid) != "PASS":
            details["controls"].append(
                {
                    "nodeid": nodeid,
                    "before": before.nodes.get(nodeid),
                    "after": after.nodes.get(nodeid),
                }
            )
    if details["controls"]:
        return _delta("FAIL", "CONTROL_FAILED", **details)
    for nodeid in spec.targets:
        status = after.nodes.get(nodeid)
        if status != "PASS":
            report = next((item for item in after.reports if item.nodeid == nodeid), None)
            actual = None
            if report and report.call is not None:
                actual = report.call.message
            details["failed"].append(
                {
                    "nodeid": nodeid,
                    "expected": "PASS",
                    "actual": status,
                    "message": actual,
                    "before": before.nodes.get(nodeid),
                }
            )
    if details["failed"]:
        return _delta("FAIL", "REPRO_STILL_FAILS", **details)
    return _delta("PASS", "REPRO_PASS")


def compare_regression(before: CheckResult, after: CheckResult) -> Delta:
    blocked_before = _require_complete(before, "regression-before")
    if blocked_before is not None:
        return blocked_before
    if after.collection_errors and before.complete and not before.collection_errors:
        return _delta(
            "FAIL",
            "COLLECTION_REGRESSION",
            collection_errors=list(after.collection_errors),
        )
    blocked_after = _require_complete(after, "regression-after")
    if blocked_after is not None:
        if after.collection_errors:
            return _delta(
                "FAIL",
                "COLLECTION_REGRESSION",
                collection_errors=list(after.collection_errors),
            )
        return blocked_after

    before_nodes = dict(before.nodes)
    after_nodes = dict(after.nodes)
    missing = sorted(set(before_nodes) - set(after_nodes))
    added = sorted(set(after_nodes) - set(before_nodes))
    if missing or added:
        return _delta("FAIL", "NODE_SET_CHANGED", missing=missing, added=added)

    changes: list[dict[str, str]] = []
    review: list[dict[str, str]] = []
    for nodeid, old in before_nodes.items():
        new = after_nodes[nodeid]
        if old == new:
            if old in _FAIL_LIKE:
                old_fp = before.fingerprints.get(nodeid) or before.failures.get(nodeid)
                new_fp = after.fingerprints.get(nodeid) or after.failures.get(nodeid)
                if old_fp and new_fp and old_fp != new_fp:
                    review.append(
                        {
                            "nodeid": nodeid,
                            "before": old,
                            "after": new,
                            "before_fingerprint": old_fp,
                            "after_fingerprint": new_fp,
                        }
                    )
            continue
        record = {"nodeid": nodeid, "before": old, "after": new}
        if old == "PASS" and new != "PASS":
            changes.append(record)
            continue
        if old in _FAIL_LIKE and new == "PASS":
            continue
        if old in _FAIL_LIKE and new in _SKIP_LIKE:
            review.append(record)
            continue
        if old in _FAIL_LIKE and new in _FAIL_LIKE:
            old_fp = before.fingerprints.get(nodeid) or before.failures.get(nodeid)
            new_fp = after.fingerprints.get(nodeid) or after.failures.get(nodeid)
            if old_fp != new_fp:
                review.append({**record, "before_fingerprint": old_fp or "", "after_fingerprint": new_fp or ""})
            continue
        if old in _SKIP_LIKE and new == "PASS":
            continue
        if old in _SKIP_LIKE and new in _SKIP_LIKE:
            continue
        if old in _SKIP_LIKE and new in _FAIL_LIKE:
            changes.append(record)
            continue
        if new in _FAIL_LIKE:
            changes.append(record)
            continue
        review.append(record)
    if changes:
        reason = "NEW_REGRESSION"
        if any(item["before"] == "PASS" and item["after"] == "SKIP" for item in changes):
            reason = "NEW_REGRESSION"
        return _delta("FAIL", reason, changes=changes, review=review)
    if review:
        return _delta("REVIEW", "FAILURE_CHANGED", changes=review)
    return _delta("PASS", "REGRESSION_PASS")


def _lint_counter(findings: tuple[LintFinding, ...], *, with_anchor: bool) -> Counter:
    counter: Counter = Counter()
    for item in findings:
        message = " ".join(item.message.split())
        if with_anchor:
            counter[(item.path, item.code, message, item.anchor)] += 1
        else:
            counter[(item.path, item.code, message)] += 1
    return counter


def compare_lint(before: CheckResult, after: CheckResult) -> Delta:
    if not before.lint_configured and not after.lint_configured:
        return _delta("PASS", "NOT_CONFIGURED")
    if before.lint_configured != after.lint_configured:
        return _delta("ERROR", "LINT_CONFIG_MISMATCH")
    blocked_before = _require_complete(before, "lint-before")
    if blocked_before is not None:
        return blocked_before
    blocked_after = _require_complete(after, "lint-after")
    if blocked_after is not None:
        return blocked_after

    before_full = _lint_counter(before.lint, with_anchor=True)
    after_full = _lint_counter(after.lint, with_anchor=True)
    remaining_before = before_full - after_full
    remaining_after = after_full - before_full
    if not remaining_before and not remaining_after:
        return _delta("PASS", "LINT_PASS")

    before_plain = Counter()
    after_plain = Counter()
    for (path, code, message, _anchor), count in remaining_before.items():
        before_plain[(path, code, message)] += count
    for (path, code, message, _anchor), count in remaining_after.items():
        after_plain[(path, code, message)] += count

    increased = []
    for key, count in after_plain.items():
        old = before_plain.get(key, 0)
        if count > old:
            increased.append({"key": list(key), "before": old, "after": count})
    if increased:
        # Count increases of the same rule/message are new diagnostics.
        after_total = Counter((item.path, item.code, " ".join(item.message.split())) for item in after.lint)
        before_total = Counter((item.path, item.code, " ".join(item.message.split())) for item in before.lint)
        grew = [
            {"path": path, "code": code, "message": message, "before": before_total[(path, code, message)], "after": count}
            for (path, code, message), count in after_total.items()
            if count > before_total[(path, code, message)]
        ]
        if grew:
            return _delta(
                "FAIL",
                "NEW_LINT",
                added=grew,
                before=[to_json_dict(item) for item in before.lint],
                after=[to_json_dict(item) for item in after.lint],
            )

    # Remaining items share path/rule/message; accept only if leftover counts match
    # and the difference is explained as a confirmed line shift (anchors present).
    if before_plain == after_plain:
        return _delta(
            "REVIEW",
            "LINT_AMBIGUOUS",
            before=[to_json_dict(item) for item in before.lint],
            after=[to_json_dict(item) for item in after.lint],
        )
    if after_plain - before_plain:
        return _delta(
            "FAIL",
            "NEW_LINT",
            added=[list(key) for key in (after_plain - before_plain)],
            before=[to_json_dict(item) for item in before.lint],
            after=[to_json_dict(item) for item in after.lint],
        )
    return _delta(
        "REVIEW",
        "LINT_AMBIGUOUS",
        before=[to_json_dict(item) for item in before.lint],
        after=[to_json_dict(item) for item in after.lint],
    )


def decide(*deltas: Delta) -> Verification:
    outcomes = [item.outcome for item in deltas]
    if "ERROR" in outcomes:
        chosen = next(item for item in deltas if item.outcome == "ERROR")
    elif "FAIL" in outcomes:
        chosen = next(item for item in deltas if item.outcome == "FAIL")
    elif "REVIEW" in outcomes:
        chosen = next(item for item in deltas if item.outcome == "REVIEW")
    else:
        chosen = deltas[-1] if deltas else _delta("ERROR", "NO_CHECKS")
        if all(item.outcome == "PASS" for item in deltas):
            chosen = _delta("PASS", "VERIFIED")
    status = host_status_for(chosen.outcome)
    replay, exit_code = replay_status_for(chosen.outcome)
    return Verification(
        outcome=chosen.outcome,  # type: ignore[arg-type]
        reason=chosen.reason,
        delta={item.reason: to_json_dict(item) for item in deltas},
        checks={},
        status=status,
        exit_code=exit_code,
    )


def semantic_checks(collected: CollectedChecks) -> dict[str, Any]:
    def node_view(result: CheckResult) -> dict[str, Any]:
        return {
            "nodes": dict(result.nodes),
            "fingerprints": dict(result.fingerprints),
            "lint": [
                {
                    "path": item.path,
                    "code": item.code,
                    "message": item.message,
                    "anchor": item.anchor,
                }
                for item in result.lint
            ],
            "complete": result.complete,
            "collection_errors": list(result.collection_errors),
        }

    return {
        "repro": node_view(collected.repro),
        "regression": node_view(collected.regression),
        "lint": node_view(collected.lint),
    }


def verify_candidate(
    work: Workspace,
    baseline: CollectedChecks,
    proof: FrozenRepro,
    patch: Patch,
    checks: CheckCollector,
) -> Verification:
    try:
        with work.apply_checked(patch) as clean:
            after = checks.collect(clean, proof)
    except WorkspaceError as exc:
        return Verification(
            outcome="FAIL",
            reason="PATCH_REJECTED",
            delta={"error": str(exc)},
            checks={},
            status="FAILED",
            exit_code=1,
        )
    result = decide(
        compare_repro(proof, baseline.repro, after.repro),
        compare_regression(baseline.regression, after.regression),
        compare_lint(baseline.lint, after.lint),
    )
    return Verification(
        outcome=result.outcome,
        reason=result.reason,
        delta=result.delta,
        checks={
            "baseline": {
                "repro": check_result_to_dict(baseline.repro),
                "regression": check_result_to_dict(baseline.regression),
                "lint": check_result_to_dict(baseline.lint),
            },
            "candidate": {
                "repro": check_result_to_dict(after.repro),
                "regression": check_result_to_dict(after.regression),
                "lint": check_result_to_dict(after.lint),
            },
            "patch_sha256": patch.sha256,
            "tree_sha256": patch.tree_sha256,
        },
        status=result.status,
        exit_code=result.exit_code,
    )


def _assert_reference_records(work: Workspace, proof: FrozenRepro, manifest: Mapping[str, Any]) -> None:
    prefix = REPRO_RELATIVE_PATH + "::"
    expected: list[str] = []
    for nodeid in tuple(proof.spec.targets) + tuple(proof.spec.controls):
        if not str(nodeid).startswith(prefix):
            expected.append(str(nodeid))
    rows = manifest.get("referenced_tests") or []
    if not isinstance(rows, list):
        raise WorkspaceError("referenced tests are malformed")
    found = [str(row.get("nodeid")) for row in rows if isinstance(row, Mapping)]
    if len(found) != len(rows) or sorted(found) != sorted(expected):
        raise WorkspaceError("referenced test record does not match the frozen spec")


def _semantic_equal(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    return to_json_dict(left) == to_json_dict(right)


def verify(repo: Path, bundle: Path) -> Verification:
    from resolver.artifacts import load_verified_bundle

    started = time.monotonic()
    try:
        run = load_verified_bundle(bundle)
    except Exception as exc:
        status, code = replay_status_for("ERROR")
        return Verification(
            outcome="ERROR",
            reason="BUNDLE_INVALID",
            delta={"error": str(exc)},
            checks={},
            status=status,
            exit_code=code,
        )
    try:
        image_id = resolve_image_id(run.profile, pinned=run.image_id)
    except Exception as exc:
        status, code = replay_status_for("ERROR")
        return Verification(
            outcome="ERROR",
            reason="IMAGE_MISSING",
            delta={"error": str(exc)},
            checks={},
            status=status,
            exit_code=code,
        )
    clock = BudgetClock(run.profile.budget.wall_seconds, run.profile.budget.command_seconds)
    checks = CheckCollector(run.profile, image_id=image_id, clock=clock)
    try:
        excluded = tuple(run.manifest.get("excluded_paths") or ())
        view = build_public_view(str(run.manifest.get("view") or "local"), excluded)
        with open_workspace(repo, run.base_sha, run.profile, out=None, view=view) as work:
            assert_sealed_view(work, run.manifest)
            _assert_reference_records(work, run.proof, run.manifest)
            before = checks.collect(work.check_copy_from_base(), run.proof)
            recorded = run.baseline_semantic
            current = semantic_checks(before)
            if recorded and not _semantic_equal(recorded, current):
                status, code = replay_status_for("REVIEW")
                return Verification(
                    outcome="REVIEW",
                    reason="UNSTABLE_CHECK",
                    delta={"recorded": recorded, "current": current},
                    checks={"baseline": current},
                    status=status,
                    exit_code=code,
                )
            result = verify_candidate(work, before, run.proof, run.patch, checks)
            if run.candidate_semantic:
                candidate_now = {
                    "repro": result.checks.get("candidate", {}).get("repro"),
                    "regression": result.checks.get("candidate", {}).get("regression"),
                    "lint": result.checks.get("candidate", {}).get("lint"),
                }
                # Compare node maps rather than full stored reports.
                recorded_nodes = {
                    "repro": (run.candidate_semantic.get("repro") or {}).get("nodes"),
                    "regression": (run.candidate_semantic.get("regression") or {}).get("nodes"),
                }
                current_nodes = {
                    "repro": ((candidate_now.get("repro") or {}).get("nodes")),
                    "regression": ((candidate_now.get("regression") or {}).get("nodes")),
                }
                if recorded_nodes != current_nodes and result.outcome == "PASS":
                    status, code = replay_status_for("REVIEW")
                    return Verification(
                        outcome="REVIEW",
                        reason="UNSTABLE_CHECK",
                        delta={"recorded": recorded_nodes, "current": current_nodes},
                        checks=result.checks,
                        status=status,
                        exit_code=code,
                    )
            replay, code = replay_status_for(result.outcome)
            elapsed = time.monotonic() - started
            return Verification(
                outcome=result.outcome,
                reason=result.reason,
                delta=result.delta,
                checks={**dict(result.checks), "elapsed_s": elapsed, "image_id": image_id},
                status=replay,
                exit_code=code,
            )
    except Exception as exc:
        status, code = replay_status_for("ERROR")
        return Verification(
            outcome="ERROR",
            reason="INFRA_ERROR",
            delta={"error": str(exc)},
            checks={},
            status=status,
            exit_code=code,
        )
