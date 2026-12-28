"""Independent RESOLVED scoring. This module is not imported by the resolver.

Scoring restores a fresh unmasked tree, checks patch scope and source hashes,
then runs the full suite, the original target file, and the gold node in
separate processes. Hidden results never select a patch or start another repair.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

from eval.resolve_tasks import MappedTask, TaskMapError
from eval.runner import GOLD_DIR
from resolver.checks import CheckResult
from resolver.contracts import (
    REPRO_RELATIVE_PATH,
    VIEW_LOCAL,
    Patch,
    RepoProfile,
    build_public_view,
    path_is_under_root,
    sha256_bytes,
)
from resolver.verify import compare_regression
from resolver.workspace import WorkspaceError, open_workspace

SCORE_RESOLVED = "RESOLVED"
SCORE_UNRESOLVED = "UNRESOLVED"
SCORE_INVALID = "INVALID_TASK"
SCORE_ERROR = "SCORE_ERROR"
_PASS_OUTCOMES = {"passed", "PASS"}
_TERMINAL = {SCORE_RESOLVED, SCORE_UNRESOLVED, SCORE_INVALID, SCORE_ERROR}


@dataclass
class Calibration:
    status: str
    reason: str
    target_file: str
    gold_node: str
    public: CheckResult | None = None
    target: CheckResult | None = None
    gold: CheckResult | None = None


def node_executed_pass(result: CheckResult, nodeid: str) -> bool:
    """True only when observer recorded a real call pass, not a skip or exit code."""
    if not result.complete or result.nodes.get(nodeid) != "PASS":
        return False
    report = next((item for item in result.reports if item.nodeid == nodeid), None)
    if report is None or report.call is None or report.teardown is None:
        return False
    return (
        report.setup.outcome in _PASS_OUTCOMES
        and report.call.outcome in _PASS_OUTCOMES
        and report.teardown.outcome in _PASS_OUTCOMES
    )


def classify_baseline(
    public: CheckResult,
    target: CheckResult,
    gold: CheckResult,
    gold_node: str,
) -> tuple[str, str]:
    """Freeze the task before any model call. A passing gold node is not a task."""
    if not public.complete or not public.collected:
        return SCORE_ERROR, public.error or "BASELINE_UNUSABLE"
    if not target.complete or not target.collected:
        return SCORE_ERROR, target.error or "TARGET_UNUSABLE"
    if not any(status == "FAIL" for status in target.nodes.values()):
        return SCORE_INVALID, "target file has no failing test on the baseline"
    if not gold.complete and gold_node not in gold.nodes:
        return SCORE_ERROR, gold.error or "GOLD_UNUSABLE"
    status = gold.nodes.get(gold_node)
    if status is None:
        return SCORE_ERROR, "gold node was not collected"
    if status == "PASS":
        return SCORE_INVALID, "gold already passes on the baseline"
    if status in {"SKIP", "XFAIL"}:
        return SCORE_INVALID, f"gold baseline status is {status}"
    if status != "FAIL":
        return SCORE_ERROR, f"gold baseline status is {status}"
    report = next((item for item in gold.reports if item.nodeid == gold_node), None)
    if report is None or report.call is None or report.call.outcome != "failed":
        return SCORE_ERROR, "gold baseline failure was not a call failure"
    return "READY", "READY"


def judge_hidden(
    *,
    before_public: CheckResult,
    after_public: CheckResult,
    before_target: CheckResult,
    after_target: CheckResult,
    after_gold: CheckResult,
    gold_node: str,
    delivered: bool,
    replay_status: str | None,
) -> dict[str, Any]:
    """Score one already-chosen candidate. This does not compare candidates."""
    for label, result in (
        ("regression", after_public),
        ("target", after_target),
        ("gold", after_gold),
    ):
        if result.error == "BUDGET_EXHAUSTED" or not result.complete:
            return _row(
                SCORE_ERROR,
                result.error or f"{label} evidence is incomplete",
                target=_label_target(before_target, after_target),
                gold=_label_gold(after_gold, gold_node),
                new_regressions=0,
                hidden_pass=False,
                false_reject=False,
            )
    delta = compare_regression(before_public, after_public)
    if delta.outcome == "ERROR":
        return _row(
            SCORE_ERROR,
            delta.reason,
            target=_label_target(before_target, after_target),
            gold=_label_gold(after_gold, gold_node),
            new_regressions=0,
            hidden_pass=False,
            false_reject=False,
        )
    changes = list((delta.details or {}).get("changes") or [])
    new_regressions = len(changes) if delta.reason == "NEW_REGRESSION" else 0
    target_label = _label_target(before_target, after_target)
    gold_label = _label_gold(after_gold, gold_node)
    target_ok = target_label == "pass"
    gold_ok = gold_label == "pass"
    regression_ok = delta.outcome == "PASS"
    hidden_pass = bool(target_ok and gold_ok and regression_ok)
    false_reject = bool(hidden_pass and not (delivered and replay_status == "REPLAY_PASS"))
    if gold_node not in after_gold.nodes:
        return _row(
            SCORE_ERROR,
            "gold node was not collected",
            target=target_label,
            gold="missing",
            new_regressions=new_regressions,
            hidden_pass=False,
            false_reject=False,
        )
    if not hidden_pass:
        if not target_ok:
            reason = "TARGET_FAILED" if gold_label != "skip" else "GOLD_SKIPPED"
            if gold_label == "skip":
                reason = "GOLD_SKIPPED"
            elif not target_ok:
                reason = "TARGET_FAILED"
        elif gold_label == "skip":
            reason = "GOLD_SKIPPED"
        elif not gold_ok:
            reason = "GOLD_FAILED"
        elif delta.reason == "NEW_REGRESSION":
            reason = "NEW_REGRESSION"
        else:
            reason = delta.reason or "UNRESOLVED"
        return _row(
            SCORE_UNRESOLVED,
            reason,
            target=target_label,
            gold=gold_label,
            new_regressions=new_regressions,
            hidden_pass=False,
            false_reject=False,
        )
    if not delivered:
        return _row(
            SCORE_UNRESOLVED,
            "NOT_DELIVERED",
            target=target_label,
            gold=gold_label,
            new_regressions=0,
            hidden_pass=True,
            false_reject=True,
        )
    if replay_status != "REPLAY_PASS":
        return _row(
            SCORE_UNRESOLVED,
            "REPLAY_FAILED" if replay_status else "REPLAY_MISSING",
            target=target_label,
            gold=gold_label,
            new_regressions=0,
            hidden_pass=True,
            false_reject=True,
        )
    return _row(
        SCORE_RESOLVED,
        "RESOLVED",
        target="pass",
        gold="pass",
        new_regressions=0,
        hidden_pass=True,
        false_reject=False,
    )


def _label_target(before: CheckResult, after: CheckResult) -> str:
    if set(after.nodes) != set(before.collected):
        return "fail"
    if all(node_executed_pass(after, nodeid) for nodeid in before.collected):
        return "pass"
    if any(after.nodes.get(nodeid) in {"SKIP", "XFAIL"} for nodeid in before.collected):
        return "skip"
    return "fail"


def _label_gold(result: CheckResult, gold_node: str) -> str:
    if node_executed_pass(result, gold_node):
        return "pass"
    status = result.nodes.get(gold_node)
    if status in {"SKIP", "XFAIL"}:
        return "skip"
    if status is None:
        return "missing"
    return "fail"


def _row(
    score: str,
    reason: str,
    *,
    target: str,
    gold: str,
    new_regressions: int,
    hidden_pass: bool,
    false_reject: bool,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if score not in _TERMINAL:
        raise ValueError(f"unknown score {score}")
    row = {
        "score": score,
        "reason": reason,
        "target": target,
        "gold": gold,
        "new_regressions": new_regressions,
        "hidden_pass": hidden_pass,
        "false_reject": false_reject,
    }
    if extra:
        row.update(dict(extra))
    return row


def read_gold_source(mapped: MappedTask) -> str:
    path = GOLD_DIR / mapped.gold_file
    if not path.is_file():
        raise TaskMapError(f"gold file is missing: {mapped.gold_file}")
    return path.read_text(encoding="utf-8")


def calibrate(repo: Path, base_sha: str, profile: RepoProfile, mapped: MappedTask, checks: Any) -> Calibration:
    """Run the unmasked baseline in its own processes, before the model starts."""
    gold_source = read_gold_source(mapped)
    with open_workspace(repo, base_sha, profile, out=None, view=build_public_view(VIEW_LOCAL)) as work:
        source = work.check_copy_from_base()
        public = checks.run_regression(source)
        target = checks.run_explicit(work.check_copy_from_base(), [mapped.target_file], kind="target")
        gold = checks.run_explicit(
            work.check_copy_from_base(),
            [mapped.gold_node],
            extra_files={mapped.gold_relative: gold_source},
            kind="gold",
        )
    status, reason = classify_baseline(public, target, gold, mapped.gold_node)
    return Calibration(
        status=status,
        reason=reason,
        target_file=mapped.target_file,
        gold_node=mapped.gold_node,
        public=public,
        target=target,
        gold=gold,
    )


def diff_paths(data: bytes) -> tuple[str, ...]:
    paths: list[str] = []
    for raw in data.splitlines():
        if not raw.startswith(b"diff --git "):
            continue
        text = raw.decode("utf-8", "replace")
        marker = " b/"
        if marker not in text:
            continue
        paths.append(text.rsplit(marker, 1)[1])
    return tuple(sorted(dict.fromkeys(paths)))


def patch_from_bytes(data: bytes, *, tree_sha256: str = "") -> Patch:
    paths = diff_paths(data)
    return Patch(data=data, sha256=sha256_bytes(data), paths=paths, tree_sha256=tree_sha256)


def patch_scope_error(patch: Patch, profile: RepoProfile) -> str | None:
    if sha256_bytes(patch.data) != patch.sha256:
        return "patch hash does not match patch bytes"
    if not patch.data.strip() or not patch.paths:
        return "candidate diff is empty"
    text = "\n" + patch.data.decode("utf-8", "replace")
    if "\nnew file mode " in text or "\ndeleted file mode " in text or "\nrename from " in text:
        return "candidate is not a source modification"
    if diff_paths(patch.data) != tuple(patch.paths):
        return "patch paths do not match the diff"
    for path in patch.paths:
        if not path.endswith(".py") or not path_is_under_root(path, profile.source_roots):
            return f"candidate path is outside source roots: {path}"
    return None


def load_attempt_patches(bundle: Path) -> list[tuple[int, Patch]]:
    attempt_dir = Path(bundle) / "attempts"
    if not attempt_dir.is_dir():
        return []
    found: list[tuple[int, Patch]] = []
    for path in sorted(attempt_dir.glob("[0-9][0-9].patch")):
        found.append((int(path.stem), patch_from_bytes(path.read_bytes())))
    return found


def score_candidate(
    repo: Path,
    base_sha: str,
    profile: RepoProfile,
    patch: Patch,
    calibration: Calibration,
    checks: Any,
    mapped: MappedTask,
    *,
    delivered: bool,
    replay_status: str | None,
) -> dict[str, Any]:
    """Apply one compliant candidate on a fresh full tree and score it."""
    if calibration.status != "READY" or calibration.public is None or calibration.target is None:
        return _row(
            calibration.status if calibration.status in _TERMINAL else SCORE_ERROR,
            calibration.reason,
            target="na",
            gold="na",
            new_regressions=0,
            hidden_pass=False,
            false_reject=False,
        )
    scope = patch_scope_error(patch, profile)
    if scope is not None:
        return _row(
            SCORE_UNRESOLVED,
            "PATCH_SCOPE",
            target="na",
            gold="na",
            new_regressions=0,
            hidden_pass=False,
            false_reject=False,
        )
    gold_source = read_gold_source(mapped)
    try:
        with open_workspace(repo, base_sha, profile, out=None, view=build_public_view(VIEW_LOCAL)) as work:
            with work.apply_checked(patch, require_tree_digest=False) as restored:
                if (restored / REPRO_RELATIVE_PATH).exists():
                    raise WorkspaceError("scoring copy contains a model-generated test")
                source_hashes = {
                    relative: sha256_bytes(
                        restored.joinpath(*PurePosixPath(relative).parts).read_bytes()
                    )
                    for relative in patch.paths
                }
                public = checks.run_regression(restored)
                target = checks.run_explicit(
                    restored, [mapped.target_file], kind="target"
                )
                gold = checks.run_explicit(
                    restored,
                    [mapped.gold_node],
                    extra_files={mapped.gold_relative: gold_source},
                    kind="gold",
                )
    except WorkspaceError as exc:
        return _row(
            SCORE_UNRESOLVED,
            "PATCH_REJECTED",
            target="na",
            gold="na",
            new_regressions=0,
            hidden_pass=False,
            false_reject=False,
            extra={"error": str(exc)},
        )
    judged = judge_hidden(
        before_public=calibration.public,
        after_public=public,
        before_target=calibration.target,
        after_target=target,
        after_gold=gold,
        gold_node=mapped.gold_node,
        delivered=delivered,
        replay_status=replay_status,
    )
    judged["candidate_hash"] = patch.sha256
    judged["source_hashes"] = source_hashes
    return judged


def score_sealed_run(
    repo: Path,
    bundle: Path,
    base_sha: str,
    profile: RepoProfile,
    mapped: MappedTask,
    calibration: Calibration,
    checks: Any,
    *,
    verify_fn: Any | None = None,
) -> dict[str, Any]:
    """Score the first and last compliant attempts. The last one is official."""
    manifest = json.loads((Path(bundle) / "manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise TaskMapError("manifest must be an object")
    attempts = load_attempt_patches(bundle)
    compliant = [(number, patch) for number, patch in attempts if patch_scope_error(patch, profile) is None]
    host_status = str(manifest.get("status") or "")
    usage = manifest.get("usage") if isinstance(manifest.get("usage"), dict) else {}
    tokens = int((usage or {}).get("tokens") or 0)
    duration = manifest.get("elapsed_s")
    base_row = {
        "host_status": host_status,
        "host_reason": manifest.get("reason"),
        "attempts": len(attempts),
        "tokens": tokens,
        "duration_s": duration,
        "repro_valid": _repro_valid(manifest),
        "repro_review": "pending" if _repro_valid(manifest) else "not_frozen",
        "replay": None,
        "candidate_hash": None,
    }
    if calibration.status != "READY":
        base_row.update(
            score=calibration.status,
            reason=calibration.reason,
            target="na",
            gold="na",
            new_regressions=0,
            hidden_pass=False,
            false_reject=False,
            first_hidden=None,
            final_hidden=None,
        )
        return base_row
    if not compliant:
        base_row.update(
            score=SCORE_UNRESOLVED,
            reason="NO_CANDIDATE",
            target="na",
            gold="na",
            new_regressions=0,
            hidden_pass=False,
            false_reject=False,
            first_hidden=None,
            final_hidden=None,
        )
        return base_row

    replay_status = None
    replay_outcome = None
    if host_status == "VERIFIED":
        if verify_fn is None:
            from resolver.verify import verify as verify_fn  # noqa: PLC0415
        verification = verify_fn(repo, bundle)
        replay_status = verification.status
        replay_outcome = verification.outcome
        base_row["replay"] = replay_status
        from resolver.artifacts import write_replay_verification
        import uuid

        record = write_replay_verification(
            repo=Path(repo),
            bundle=Path(bundle),
            result=verification,
            replay_id=uuid.uuid4().hex[:12],
        )
        base_row["replay_record"] = str(record)
        if replay_outcome == "ERROR":
            base_row.update(
                score=SCORE_ERROR,
                reason=verification.reason or "REPLAY_INFRA",
                target="na",
                gold="na",
                new_regressions=0,
                hidden_pass=False,
                false_reject=False,
                first_hidden=None,
                final_hidden=None,
            )
            return base_row

    first_patch = compliant[0][1]
    final_patch = compliant[-1][1]
    delivered = host_status == "VERIFIED" and replay_status == "REPLAY_PASS"
    fix = Path(bundle) / "fix.patch"
    if delivered:
        if not fix.is_file() or fix.read_bytes() != final_patch.data:
            delivered = False
            replay_status = "REPLAY_FAIL"
            base_row["replay"] = replay_status
    final = score_candidate(
        repo,
        base_sha,
        profile,
        final_patch,
        calibration,
        checks,
        mapped,
        delivered=delivered,
        replay_status=replay_status if delivered else None,
    )
    if final.get("score") == SCORE_ERROR:
        base_row.update(final)
        base_row["first_hidden"] = None
        base_row["final_hidden"] = None
        return base_row
    if len(compliant) == 1:
        first_hidden = bool(final.get("hidden_pass"))
    else:
        first = score_candidate(
            repo,
            base_sha,
            profile,
            first_patch,
            calibration,
            checks,
            mapped,
            delivered=False,
            replay_status=None,
        )
        if first.get("score") == SCORE_ERROR:
            base_row.update(first)
            base_row["first_hidden"] = None
            base_row["final_hidden"] = None
            return base_row
        first_hidden = bool(first.get("hidden_pass"))
    base_row.update(final)
    base_row["candidate_hash"] = final_patch.sha256
    base_row["first_hidden"] = first_hidden
    base_row["final_hidden"] = bool(final.get("hidden_pass"))
    base_row["replay"] = replay_status
    return base_row


def _repro_valid(manifest: Mapping[str, Any]) -> bool:
    events = manifest.get("events") or []
    if not isinstance(events, list):
        return False
    names = {item.get("name") for item in events if isinstance(item, dict)}
    return "repro_frozen" in names
