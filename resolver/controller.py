"""Host controller: reproduce, freeze, repair, verify, and seal."""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

from agent.loop import LoopAbort, run_loop
from harness.limits import AGENT_TEMPERATURE
from resolver.artifacts import save_attempt, seal_bundle
from resolver.budget import BudgetExhausted, SharedBudget
from resolver.checks import CheckCollector, resolve_image_id
from resolver.contracts import (
    REPRO_RELATIVE_PATH,
    VIEW_ASSISTED,
    VIEW_AUTONOMOUS,
    VIEW_LOCAL,
    CheckResult,
    CollectedChecks,
    FrozenRepro,
    Patch,
    ReproSpec,
    ResolveRequest,
    ResolveResult,
    Verification,
    canonical_json,
    sha256_bytes,
    to_json_dict,
)
from resolver.tools import PolicyViolation, ResolverTools, schemas_for
from resolver.verify import ReproInvalid, validate_repro, verify_candidate
from resolver.workspace import Workspace, WorkspaceError

ACTIONABLE = {
    "REPRO_STILL_FAILS",
    "NEW_REGRESSION",
    "NEW_LINT",
    "CONTROL_FAILED",
    "PATCH_REJECTED",
}
EXIT_CODES = {
    "VERIFIED": 0,
    "FAILED": 1,
    "NEEDS_HUMAN": 2,
    "INFRA_ERROR": 3,
}

_REPRO_EXAMPLE = """
{"source": "def test_observed_behavior():\\n    assert observed == expected, 'behavior_marker'\\n",
 "targets": ["tests/_resolver/test_repro.py::test_observed_behavior"],
 "controls": [],
 "evidence": {"tests/_resolver/test_repro.py::test_observed_behavior": "public contract for the observed behavior"},
 "markers": {"tests/_resolver/test_repro.py::test_observed_behavior": {"message": "behavior_marker"}}}
""".strip()


def repro_prompt(view: str) -> str:
    """Reproduction instructions. The example is a format sample, not a task."""
    lines = [
        "You are reproducing one software issue before any source edit is allowed.",
        "Read the public files in this view and submit a reproduction.",
        "The host writes an independent module to tests/_resolver/test_repro.py.",
        "Each generated target and control must be a top-level function named",
        "tests/_resolver/test_repro.py::test_...",
        "Each generated target needs a public evidence string and a unique assertion marker",
        'object {"message": "<exact text that appears in the assertion>"}.',
        "Example submit_repro arguments, showing format only:",
        _REPRO_EXAMPLE,
        "Do not edit source files. Do not claim the issue is fixed.",
        "If a submission is rejected, use the returned error and submit once more.",
    ]
    if view == VIEW_ASSISTED:
        lines.append(
            "Assisted view: references may cite public node ids that already fail. "
            "Use an empty source only when those nodes cover every symptom. "
            "If a symptom has no failing public node, also submit an independent module."
        )
    elif view == VIEW_AUTONOMOUS:
        lines.append(
            "Autonomous view: some project tests are outside this view. "
            "Submit an independent module. references are rejected."
        )
    else:
        lines.append(
            "References to existing tests are rejected in this view. Submit an independent module."
        )
    return "\n".join(lines)


REPRO_PROMPT = repro_prompt(VIEW_LOCAL)

REPAIR_PROMPT = """
You are repairing one software issue after a frozen reproduction.
Edit only tracked Python source files with a unique search-replace.
Keep already passing behavior. Submit the patch when the frozen checks pass.
Do not modify tests, the frozen reproduction, or files outside this public view.
""".strip()


def prompt_fingerprint() -> str:
    payload = "\n".join(
        (
            repro_prompt(VIEW_LOCAL),
            repro_prompt(VIEW_ASSISTED),
            repro_prompt(VIEW_AUTONOMOUS),
            REPAIR_PROMPT,
        )
    )
    return sha256_bytes(payload.encode("utf-8"))


def resolve(
    req: ResolveRequest,
    work: Workspace,
    client: Any,
    *,
    model: str,
    checks: Any | None = None,
    budget: SharedBudget | None = None,
    harness_sha: str = "local",
) -> ResolveResult:
    started = time.monotonic()
    if req.view not in {VIEW_LOCAL, VIEW_ASSISTED, VIEW_AUTONOMOUS}:
        return _result(work, "INFRA_ERROR", "UNSUPPORTED_VIEW", None, {}, started=started)
    if work.public_view.name != req.view:
        return _result(work, "INFRA_ERROR", "VIEW_MISMATCH", None, {}, started=started)
    budget = budget or SharedBudget(req.profile.budget)
    events: list[dict[str, Any]] = []
    trace: list[dict[str, Any]] = []
    proof: FrozenRepro | None = None
    baseline: CollectedChecks | None = None
    last_patch: Patch | None = None
    last_verification: Verification | None = None
    status = "INFRA_ERROR"
    reason = "UNFINISHED"
    try:
        _event(events, "prepare_started")
        if checks is None:
            image_id = resolve_image_id(req.profile)
            checks = CheckCollector(
                req.profile,
                image_id=image_id,
                clock=budget.clock,
                work_root=work.temp_root,
            )
        else:
            image_id = getattr(checks, "image_id", "fake-image")
        baseline_reg = checks.run_regression(work.check_copy_from_base())
        baseline_lint = checks.run_lint(work.check_copy_from_base())
        blocked = _baseline_block(baseline_reg, baseline_lint, budget)
        if blocked is not None:
            status, reason = blocked
            return _finish(
                work, req, status, reason, proof, last_patch, last_verification,
                baseline, events, trace, budget, harness_sha, image_id, started, model,
            )

        proof, repro_before, stop = _reproduce(
            req, work, client, model, checks, budget, events, trace,
            public_nodes=tuple(baseline_reg.collected),
        )
        if stop is not None:
            status, reason = stop
            return _finish(
                work, req, status, reason, proof, last_patch, last_verification,
                baseline, events, trace, budget, harness_sha, image_id, started, model,
            )
        assert proof is not None and repro_before is not None
        baseline = CollectedChecks(repro=repro_before, regression=baseline_reg, lint=baseline_lint)
        _event(events, "repro_frozen")

        feedback = None
        last_hash = None
        for attempt in range(1, budget.patch_limit + 1):
            budget.consume_patch_attempt()
            stop = _repair(
                req, work, client, model, checks, budget, proof, baseline,
                feedback, events, trace, attempt,
            )
            if stop is not None:
                if stop == ("FAILED", "PATCH_REJECTED") and attempt < budget.patch_limit:
                    feedback = {
                        "attempt": attempt,
                        "reason": "PATCH_REJECTED",
                        "failed": [],
                        "observation": "exported candidate was rejected before verification",
                        "expected": "only tracked source edits relative to the baseline",
                        "next_action": "Undo disallowed file changes and keep a unique source replacement.",
                    }
                    continue
                status, reason = stop
                break
            try:
                patch = work.export_checked_diff()
            except WorkspaceError as exc:
                if "empty" in str(exc):
                    status, reason = "FAILED", "NO_PATCH"
                    break
                last_verification = Verification(
                    outcome="FAIL",
                    reason="PATCH_REJECTED",
                    delta={"error": str(exc)},
                    checks={},
                    status="FAILED",
                    exit_code=1,
                )
                if attempt < budget.patch_limit:
                    feedback = _public_feedback(attempt, last_verification)
                    continue
                status, reason = "FAILED", "PATCH_REJECTED"
                break
            last_patch = patch
            save_attempt(work.out or Path("."), attempt, patch, {"note": "candidate"})
            _event(events, "candidate_saved", attempt=attempt, sha256=patch.sha256)
            if last_hash is not None and patch.sha256 == last_hash:
                status, reason = "FAILED", "NO_PROGRESS"
                break
            verification = verify_candidate(work, baseline, proof, patch, checks)
            last_verification = verification
            save_attempt(
                work.out or Path("."),
                attempt,
                patch,
                {"checks": verification.checks, "reason": verification.reason, "delta": to_json_dict(verification.delta)},
            )
            if verification.outcome == "PASS":
                status, reason = "VERIFIED", verification.reason or "VERIFIED"
                _event(events, "verified", attempt=attempt)
                break
            if verification.outcome == "REVIEW":
                status, reason = "NEEDS_HUMAN", verification.reason
                break
            if verification.outcome == "ERROR":
                status = "NEEDS_HUMAN" if verification.reason == "BUDGET_EXHAUSTED" else "INFRA_ERROR"
                reason = verification.reason
                break
            if attempt >= budget.patch_limit or verification.reason not in ACTIONABLE:
                status, reason = "FAILED", verification.reason
                break
            last_hash = patch.sha256
            feedback = _public_feedback(attempt, verification)
        else:
            if status == "INFRA_ERROR" and reason == "UNFINISHED":
                status, reason = "FAILED", last_verification.reason if last_verification else "NO_PATCH"
        return _finish(
            work, req, status, reason, proof, last_patch, last_verification,
            baseline, events, trace, budget, harness_sha, image_id, started, model,
        )
    except BudgetExhausted:
        return _finish(
            work, req, "NEEDS_HUMAN", "BUDGET_EXHAUSTED", proof, last_patch, last_verification,
            baseline, events, trace, budget, harness_sha, getattr(checks, "image_id", ""), started, model,
        )
    except PolicyViolation as exc:
        return _finish(
            work, req, "FAILED", "POLICY_VIOLATION", proof, last_patch, last_verification,
            baseline, events, trace, budget, harness_sha, getattr(checks, "image_id", ""), started, model,
            extra_reason=str(exc),
        )
    except LoopAbort as exc:
        mapped = _map_abort(exc)
        return _finish(
            work, req, mapped[0], mapped[1], proof, last_patch, last_verification,
            baseline, events, trace, budget, harness_sha, getattr(checks, "image_id", ""), started, model,
        )
    except Exception as exc:
        return _finish(
            work, req, "INFRA_ERROR", "INFRA_ERROR", proof, last_patch, last_verification,
            baseline, events, trace, budget, harness_sha, getattr(checks, "image_id", ""), started, model,
            extra_reason=f"{type(exc).__name__}: {exc}",
        )


def _reproduce(req, work, client, model, checks, budget, events, trace, public_nodes: tuple[str, ...] = ()):
    last_error = "NO_REPRO"
    proof = None
    before = None
    for _ in range(budget.repro_limit):
        tools = ResolverTools(
            work,
            req.profile,
            checks=checks,
            budget=budget,
            phase="REPRODUCE",
            public_nodes=public_nodes,
            view_name=req.view,
        )
        messages = [
            {"role": "system", "content": repro_prompt(req.view)},
            {
                "role": "user",
                "content": _user_context(req.issue, "REPRODUCE", budget, last_error if last_error != "NO_REPRO" else None),
            },
        ]
        loop = _run_phase(client, model, messages, tools, budget, trace, "REPRODUCE")
        pending = tools.pending_repro
        if pending is None:
            if tools.repro_error:
                last_error = tools.repro_error
                _event(events, "repro_rejected", reason=last_error)
                continue
            if loop.get("termination") == "completed":
                return None, None, ("NEEDS_HUMAN", "NO_REPRO")
            if budget.exhausted():
                return None, None, ("NEEDS_HUMAN", "BUDGET_EXHAUSTED")
            return None, None, ("NEEDS_HUMAN", "NO_REPRO")
        spec: ReproSpec = pending["spec"]
        if req.view == VIEW_AUTONOMOUS:
            rejected = _autonomous_repro_error(spec)
            if rejected is not None:
                last_error = rejected
                _event(events, "repro_rejected", reason=last_error)
                continue
        before = checks.run_repro(work.check_copy_from_base(), spec)
        infra = _check_infra(before, budget)
        if infra is not None:
            return None, before, infra
        try:
            proof = validate_repro(spec, before)
        except ReproInvalid as exc:
            last_error = str(exc)
            _event(events, "repro_rejected", reason=last_error)
            proof = None
            continue
        public_nodes = tuple(before.collected)
        return proof, before, None
    return None, before, ("NEEDS_HUMAN", "REPRO_FAILED")


def _repair(req, work, client, model, checks, budget, proof, baseline, feedback, events, trace, attempt):
    public_nodes = tuple(baseline.regression.collected)
    tools = ResolverTools(
        work,
        req.profile,
        checks=checks,
        budget=budget,
        phase="REPAIR",
        frozen_spec=proof.spec,
        public_nodes=public_nodes,
        view_name=req.view,
    )
    messages = [
        {"role": "system", "content": REPAIR_PROMPT},
        {
            "role": "user",
            "content": _user_context(
                req.issue,
                "REPAIR",
                budget,
                feedback,
                evidence=_evidence_summary(proof),
                attempt=attempt,
            ),
        },
    ]
    _run_phase(client, model, messages, tools, budget, trace, "REPAIR")
    if tools.patch_submitted:
        _event(events, "first_edit" if attempt == 1 else "retry_edit", attempt=attempt)
        return None
    try:
        work.export_checked_diff()
        _event(events, "first_edit" if attempt == 1 else "retry_edit", attempt=attempt)
        return None
    except WorkspaceError as exc:
        if "empty" in str(exc):
            return ("FAILED", "NO_PATCH")
        return ("FAILED", "PATCH_REJECTED")


def _phase_stop(tools: ResolverTools) -> str | None:
    if tools.pending_repro or tools.patch_submitted:
        return "submitted"
    if tools.repro_error:
        return "repro_rejected"
    return None


def _run_phase(client, model, messages, tools: ResolverTools, budget, trace, phase: str) -> dict[str, Any]:
    def dispatch(name: str, args: dict[str, Any]):
        started_tool = time.perf_counter()
        try:
            outcome = tools.dispatch(name, args)
        except PolicyViolation:
            raise
        except BudgetExhausted:
            raise
        trace.append({
            "phase": phase,
            "tool": name,
            "arguments": args,
            "result": outcome.text,
            "elapsed_s": time.perf_counter() - started_tool,
            "usage": budget.snapshot(),
        })
        return outcome

    remaining_calls = max(1, budget.limits.model_calls - budget.model_calls)
    try:
        result = run_loop(
            client=_no_retry(client),
            model=model,
            messages=messages,
            tool_schemas=schemas_for(tools.phase),
            dispatch=dispatch,
            max_steps=remaining_calls,
            budget=budget,
            stop_condition=lambda: _phase_stop(tools),
            temperature=AGENT_TEMPERATURE,
            legacy_tool_errors=False,
        )
        trace.append({
            "phase": phase,
            "event": "model_loop",
            "termination": result.get("termination"),
            "elapsed_s": result.get("latency"),
            "usage": budget.snapshot(),
        })
        return result
    except PolicyViolation as exc:
        raise LoopAbort("FAILED", "POLICY_VIOLATION") from exc


def _baseline_block(regression: CheckResult, lint: CheckResult, budget: SharedBudget):
    if regression.error == "BUDGET_EXHAUSTED" or lint.error == "BUDGET_EXHAUSTED" or budget.remaining_seconds() <= 0:
        return ("NEEDS_HUMAN", "BUDGET_EXHAUSTED")
    if not regression.complete or regression.collection_errors or not regression.collected:
        return ("INFRA_ERROR", "BASELINE_UNUSABLE")
    if lint.lint_configured and not lint.complete:
        return ("INFRA_ERROR", "BASELINE_UNUSABLE")
    return None


def _check_infra(result: CheckResult, budget: SharedBudget):
    if result.error == "BUDGET_EXHAUSTED" or budget.remaining_seconds() <= 0:
        return ("NEEDS_HUMAN", "BUDGET_EXHAUSTED")
    if not result.complete and not result.collection_errors:
        return ("INFRA_ERROR", result.error or "INCOMPLETE_EVIDENCE")
    return None


def _finish(
    work, req, status, reason, proof, patch, verification, baseline, events, trace, budget,
    harness_sha, image_id, started, model, extra_reason: str | None = None,
) -> ResolveResult:
    bundle = work.out
    if bundle is None:
        bundle = Path(".")
    verified = status == "VERIFIED" and patch is not None and proof is not None
    report = _report(req.issue, status, reason, proof, patch, verification, extra_reason, req.view)
    extra = {
        "trace.jsonl": b"".join(canonical_json(item) + b"\n" for item in trace),
        "report.md": report.encode("utf-8"),
    }
    if work.out is not None:
        if verification is not None and patch is not None:
            save_attempt(
                bundle,
                max(1, budget.patch_attempts),
                patch,
                {
                    "checks": verification.checks,
                    "reason": verification.reason,
                    "delta": to_json_dict(verification.delta),
                },
            )
        seal_bundle(
            bundle,
            manifest={
                "run_id": uuid.uuid4().hex[:12],
                "harness_sha": harness_sha,
                "base_sha": req.base_sha,
                "view": req.view,
                "filter_rules_version": work.filter_rules_version,
                "view_sha256": work.view_sha256,
                "excluded_paths": list(work.public_view.excluded),
                "excluded_hashes": dict(work.public_view.referenced),
                "referenced_tests": _referenced_tests(work, proof),
                "prompt_sha256": prompt_fingerprint(),
                "image_id": image_id,
                "status": status,
                "reason": reason,
                "last_attempt": budget.patch_attempts or 1,
                "changed_paths": list(patch.paths) if patch is not None else [],
                "tree_sha256": patch.tree_sha256 if patch is not None else "",
                "model": model,
                "model_calls": budget.model_calls,
                "usage": budget.snapshot(),
                "events": events,
                "elapsed_s": time.monotonic() - started,
            },
            profile_bytes=req.profile.raw_bytes,
            proof=proof,
            patch=patch,
            verified=verified,
            extra_files=extra,
        )
        _event(events, "sealed")
    return ResolveResult(
        status=status,
        reason=reason,
        bundle_dir=bundle,
        candidate_sha256=patch.sha256 if patch is not None else None,
        counters=budget.snapshot(),
        exit_code=EXIT_CODES.get(status, 3),
    )


def _result(work, status, reason, patch, counters, started) -> ResolveResult:
    return ResolveResult(
        status=status,
        reason=reason,
        bundle_dir=work.out or Path("."),
        candidate_sha256=None,
        counters=counters,
        exit_code=EXIT_CODES.get(status, 3),
    )


def _event(events: list[dict[str, Any]], name: str, **payload: Any) -> None:
    events.append({"seq": len(events) + 1, "name": name, "t": time.monotonic(), **payload})


def _user_context(issue: str, phase: str, budget: SharedBudget, feedback: Any, evidence: str | None = None, attempt: int | None = None) -> str:
    parts = [f"Issue:\n{issue}", f"Phase: {phase}", f"Budget: {json.dumps(budget.snapshot(), ensure_ascii=False)}"]
    if attempt is not None:
        parts.append(f"Attempt: {attempt}")
    if evidence:
        parts.append(f"Frozen evidence:\n{evidence}")
    if feedback:
        parts.append(f"Feedback:\n{feedback if isinstance(feedback, str) else json.dumps(feedback, ensure_ascii=False)}")
    return "\n\n".join(parts)


def _evidence_summary(proof: FrozenRepro) -> str:
    lines = [f"source_sha256: {proof.source_sha256}"]
    for nodeid in proof.spec.targets:
        lines.append(f"target {nodeid}: {proof.spec.evidence.get(nodeid)}")
    return "\n".join(lines)


def _public_feedback(attempt: int, verification: Verification) -> dict[str, Any]:
    delta = to_json_dict(verification.delta)
    failed: list[str] = []
    observations: list[dict[str, Any]] = []
    if isinstance(delta, dict):
        error = delta.get("error")
        if error:
            observations.append({"message": error})
        for payload in delta.values():
            details = payload.get("details") if isinstance(payload, dict) else None
            if not isinstance(details, dict):
                continue
            for item in details.get("failed") or []:
                if not isinstance(item, dict):
                    continue
                nodeid = item.get("nodeid")
                if nodeid:
                    failed.append(str(nodeid))
                observations.append({
                    "nodeid": nodeid,
                    "expected": item.get("expected"),
                    "actual": item.get("actual"),
                    "message": item.get("message"),
                    "before": item.get("before"),
                })
            for item in details.get("changes") or []:
                if not isinstance(item, dict):
                    continue
                nodeid = item.get("nodeid")
                if nodeid:
                    failed.append(str(nodeid))
                observations.append({
                    "nodeid": nodeid,
                    "expected": item.get("before"),
                    "actual": item.get("after"),
                    "before": item.get("before"),
                })
            if details.get("error"):
                observations.append({"message": details.get("error")})
    return {
        "attempt": attempt,
        "reason": verification.reason,
        "failed": failed,
        "observation": observations,
        "expected": "frozen targets pass and previously passing checks stay passing",
        "delta": delta,
        "next_action": "Fix the remaining failing checks without undoing behavior that already passes.",
    }


def _report(issue, status, reason, proof, patch, verification, extra_reason, view: str) -> str:
    lines = [
        f"# Resolver report",
        "",
        f"Status: {status}",
        f"Reason: {reason}",
        "",
        "## Issue",
        issue,
        "",
        "## Evidence",
    ]
    if proof is None:
        lines.append("No frozen reproduction.")
    else:
        lines.append(_evidence_summary(proof))
    lines.extend(["", "## Patch"])
    if patch is None:
        lines.append("No candidate patch.")
    else:
        lines.append("Changed paths: " + ", ".join(patch.paths))
        lines.append(f"Patch sha256: {patch.sha256}")
    lines.extend(["", "## Verification"])
    if verification is None:
        lines.append("No candidate verification.")
    else:
        lines.append(f"{verification.outcome} / {verification.reason}")
    if extra_reason:
        lines.extend(["", "## Detail", extra_reason])
    lines.extend([
        "",
        "## Replay",
        "Run `python cli.py verify --repo <repo> --run <this directory>` without a model key.",
        "",
        "## Limits",
        f"This run used the {view} public view. It is not an independent RESOLVED score.",
    ])
    return "\n".join(lines) + "\n"


def _autonomous_repro_error(spec: ReproSpec) -> str | None:
    prefix = REPRO_RELATIVE_PATH + "::"
    if not spec.source:
        return "autonomous reproduction must be an independent module"
    for nodeid in tuple(spec.targets) + tuple(spec.controls):
        if not nodeid.startswith(prefix):
            return "autonomous reproduction must be an independent module"
    return None


def _referenced_tests(work, proof: FrozenRepro | None) -> list[dict[str, str]]:
    if proof is None:
        return []
    prefix = REPRO_RELATIVE_PATH + "::"
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for nodeid in tuple(proof.spec.targets) + tuple(proof.spec.controls):
        if nodeid.startswith(prefix) or nodeid in seen:
            continue
        seen.add(nodeid)
        path = nodeid.split("::", 1)[0]
        blob = work.blobs.get(path)
        if blob is None:
            continue
        rows.append({"nodeid": nodeid, "path": path, "sha256": sha256_bytes(blob)})
    return rows


def _map_abort(exc: LoopAbort) -> tuple[str, str]:
    if exc.reason == "BUDGET_EXHAUSTED" or exc.termination == "NEEDS_HUMAN":
        return "NEEDS_HUMAN", exc.reason or "BUDGET_EXHAUSTED"
    if exc.termination in EXIT_CODES:
        return exc.termination, exc.reason
    return "FAILED", exc.reason or "POLICY_VIOLATION"


def _no_retry(client: Any) -> Any:
    options = getattr(client, "with_options", None)
    if callable(options):
        try:
            return options(max_retries=0)
        except Exception:
            return client
    return client
