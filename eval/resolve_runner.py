"""Serial resolve-bench driver. Task ids, commands, and gold stay on this side."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from harness.limits import AGENT_TEMPERATURE
from eval.repository import git_sha
from eval.resolve_score import (
    SCORE_ERROR,
    SCORE_INVALID,
    SCORE_RESOLVED,
    SCORE_UNRESOLVED,
    Calibration,
    score_sealed_run,
)
from eval.resolve_tasks import MappedTask, TaskMapError, map_task, select_tasks
from eval.runner import HARNESS_ROOT, benchmark_spec_sha, load_dataset, resolve_repo_path
from resolver.contracts import (
    VIEW_ASSISTED,
    VIEW_AUTONOMOUS,
    RepoProfile,
    build_public_view,
    canonical_json,
    sha256_bytes,
)
from resolver.controller import prompt_fingerprint
from resolver.workspace import resolve_base

OFFICIAL_TASKS = (
    "issue-001",
    "issue-003",
    "issue-008",
    "issue-012",
    "issue-015",
    "issue-016",
)
_DONE = {SCORE_RESOLVED, SCORE_UNRESOLVED, SCORE_INVALID}


def prepare_batch(
    dataset: Sequence[dict[str, Any]],
    profile: RepoProfile,
    *,
    split: str | None,
    task_ids: Sequence[str] | None,
    repo: Path | None = None,
) -> tuple[Path, str, list[MappedTask]]:
    """Resolve the repo, one base commit, and a unique target file per task."""
    selected = select_tasks(dataset, split=split, task_ids=task_ids)
    if not selected:
        raise TaskMapError("no tasks selected")
    repos = {resolve_repo_path(task) for task in selected}
    if len(repos) != 1:
        raise TaskMapError("selected tasks do not share one repository")
    chosen_repo = Path(repo) if repo is not None else next(iter(repos))
    bases = {str(task.get("base_commit") or "") for task in selected}
    if len(bases) != 1 or not next(iter(bases)):
        raise TaskMapError("selected tasks do not share one base commit")
    base_sha = resolve_base(chosen_repo, next(iter(bases)))
    mapped = [map_task(task, profile.test_roots) for task in selected]
    return chosen_repo, base_sha, mapped


def run_resolve_bench(
    *,
    mode: str,
    profile: RepoProfile,
    out: Path,
    dataset: Sequence[dict[str, Any]] | None = None,
    split: str | None = None,
    task_ids: Sequence[str] | None = None,
    repeats: int = 1,
    repo: Path | None = None,
    model: str = "",
    image_id: str = "",
    harness_sha: str | None = None,
    resolve_fn: Callable[..., Any] | None = None,
    score_fn: Callable[..., dict[str, Any]] | None = None,
    calibrate_fn: Callable[..., Calibration] | None = None,
    client_factory: Callable[[], Any] | None = None,
    checks: Any | None = None,
    progress: Any | None = None,
) -> int:
    """Run a new batch. An existing output directory is refused."""
    if mode not in {VIEW_AUTONOMOUS, VIEW_ASSISTED}:
        raise TaskMapError("mode must be autonomous or assisted")
    if repeats < 1:
        raise TaskMapError("--n must be at least 1")
    tasks = list(dataset) if dataset is not None else load_dataset()
    chosen_repo, base_sha, mapped = prepare_batch(
        tasks, profile, split=split, task_ids=task_ids, repo=repo
    )
    destination = Path(out)
    if destination.exists():
        raise TaskMapError(f"batch directory already exists: {destination}")
    destination.mkdir(parents=True, exist_ok=False)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    harness = harness_sha if harness_sha is not None else (git_sha(HARNESS_ROOT) or "local")
    manifest = {
        "created_at": stamp,
        "mode": mode,
        "repeats": repeats,
        "tasks": [item.task_id for item in mapped],
        "base_sha": base_sha,
        "repo": str(chosen_repo),
        "model": model,
        "temperature": AGENT_TEMPERATURE,
        "image": profile.image,
        "image_id": image_id,
        "harness_sha": harness,
        "profile_sha256": sha256_bytes(profile.raw_bytes),
        "prompt_sha256": prompt_fingerprint(),
        "spec_sha256": benchmark_spec_sha(),
        "budget": {
            "model_calls": profile.budget.model_calls,
            "total_tokens": profile.budget.total_tokens,
            "wall_seconds": profile.budget.wall_seconds,
            "command_seconds": profile.budget.command_seconds,
            "repro_submissions": profile.budget.repro_submissions,
            "patch_attempts": profile.budget.patch_attempts,
        },
        "view_rule": (
            "autonomous excludes the unique test_command file before the snapshot; "
            "assisted keeps public tests"
        ),
    }
    (destination / "manifest.json").write_bytes(canonical_json(manifest))
    client = None
    rows: list[dict[str, Any]] = []
    planned = len(mapped) * repeats
    try:
        for item in mapped:
            for repeat in range(1, repeats + 1):
                print(f"start {item.task_id} r{repeat}", flush=True)
                row = _run_cell(
                    item,
                    mode=mode,
                    repeat=repeat,
                    repo=chosen_repo,
                    base_sha=base_sha,
                    profile=profile,
                    out=destination,
                    model=model,
                    image_id=image_id,
                    harness_sha=harness,
                    resolve_fn=resolve_fn,
                    score_fn=score_fn,
                    calibrate_fn=calibrate_fn,
                    client_factory=client_factory,
                    client_box=[client],
                    checks=checks,
                    progress=progress,
                )
                client = row.pop("_client", client)
                rows.append(_public_row(row, task_id=item.task_id, mode=mode, repeat=repeat))
                _append_result(destination, rows[-1])
                _write_summary(destination, rows, planned, manifest)
                print(
                    f"{item.task_id} r{repeat} {rows[-1]['score']} {rows[-1]['reason']}",
                    flush=True,
                )
    finally:
        if rows:
            _write_summary(destination, rows, planned, manifest)
    return batch_exit_code(rows, planned)


def batch_exit_code(rows: Sequence[Mapping[str, Any]], planned: int) -> int:
    """0 when every planned cell has a finished score. Missing or SCORE_ERROR is 3."""
    if len(rows) != planned:
        return 3
    for row in rows:
        if row.get("score") not in _DONE:
            return 3
    return 0


def render_summary(rows: Sequence[Mapping[str, Any]], planned: int, manifest: Mapping[str, Any]) -> str:
    """Report raw ratios. Unreviewed reproductions stay pending. Empty denominators are N/A."""
    resolved = [row for row in rows if row.get("score") == SCORE_RESOLVED]
    verified = [row for row in rows if row.get("host_status") == "VERIFIED"]
    judged = [row for row in verified if row.get("score") in {SCORE_RESOLVED, SCORE_UNRESOLVED}]
    false_accept = [row for row in judged if row.get("score") == SCORE_UNRESOLVED]
    replay_pass = [row for row in verified if row.get("replay") == "REPLAY_PASS"]
    regressions = [
        row for row in verified
        if row.get("score") in _DONE and int(row.get("new_regressions") or 0) > 0
    ]
    repro = [row for row in rows if row.get("repro_valid") is True]
    tokens = sum(int(row.get("tokens") or 0) for row in rows)
    gain = loss = edit_retries = 0
    for row in rows:
        if int(row.get("attempts") or 0) < 2:
            continue
        if row.get("first_hidden") is None or row.get("final_hidden") is None:
            continue
        edit_retries += 1
        if row.get("first_hidden") is False and row.get("final_hidden") is True:
            gain += 1
        elif row.get("first_hidden") is True and row.get("final_hidden") is False:
            loss += 1
    official = list(manifest.get("tasks") or []) == list(OFFICIAL_TASKS) and int(manifest.get("repeats") or 0) == 1
    complete = batch_exit_code(rows, planned) == 0
    invalid = any(row.get("score") == SCORE_INVALID for row in rows)
    pending = (not complete) or invalid or any(row.get("repro_review") == "pending" for row in repro)
    lines = [
        "# resolve-bench",
        "",
        f"Mode: {manifest.get('mode')}",
        f"Model: {manifest.get('model')}",
        f"Image: {manifest.get('image_id') or manifest.get('image')}",
        f"Base: {manifest.get('base_sha')}",
        f"Budget tokens per task: {((manifest.get('budget') or {}).get('total_tokens'))}",
        f"Prompt: {manifest.get('prompt_sha256')}",
        f"Profile: {manifest.get('profile_sha256')}",
        "",
        "## Metrics",
        "",
        f"- 有效复现（机械，待人工复核）: {_ratio(len(repro), planned)}",
        f"- 解决率: {_ratio(len(resolved), planned)}",
        f"- 误放: {_ratio(len(false_accept), len(judged))}",
        f"- 重放通过: {_ratio(len(replay_pass), len(verified))}",
        f"- 已交付补丁中的新增回归: {len(regressions)} / {len(verified) if verified else 'N/A'}",
        f"- 全部输入输出 tokens: {tokens}",
        f"- 每解一题成本: {_cost(tokens, len(resolved))}",
        f"- 重试净收益: {gain - loss}（改对 {gain}，改坏 {loss}，有编辑重试 {edit_retries}）",
        "",
        "## Tasks",
        "",
        "| task | repeat | score | reason | replay | target | gold | regressions | tokens |",
        "|---|---:|---|---|---|---|---|---:|---:|",
    ]
    for row in rows:
        lines.append(
            "| {task_id} | {repeat} | {score} | {reason} | {replay} | {target} | {gold} | {new_regressions} | {tokens} |".format(
                task_id=row.get("task_id"),
                repeat=row.get("repeat"),
                score=row.get("score"),
                reason=row.get("reason"),
                replay=row.get("replay") or "-",
                target=row.get("target"),
                gold=row.get("gold"),
                new_regressions=row.get("new_regressions"),
                tokens=row.get("tokens"),
            )
        )
    lines.extend(["", "## Acceptance", ""])
    if not official:
        lines.append("这一批不是六题自主验收，不对照 5/6 与 3/6。")
    else:
        resolve_met = complete and not invalid and planned == 6 and len(resolved) >= 3
        delivery_met = (
            complete
            and not invalid
            and bool(verified)
            and len(judged) == len(verified)
            and not false_accept
            and len(replay_pass) == len(verified)
            and not regressions
        )
        lines.append(
            f"六题已完整计分。机械有效复现 {len(repro)}/{planned}，人工复核仍待定，"
            "不能记成至少 5/6。"
        )
        lines.append(f"解决 {len(resolved)}/{planned}，目标至少 3/6：{'达到' if resolve_met else '未达到'}。")
        lines.append(
            f"已交付补丁重放 {_ratio(len(replay_pass), len(verified))}。"
            f"误放 {_ratio(len(false_accept), len(judged))}。"
            f"新增回归 {len(regressions)}/{len(verified) if verified else 'N/A'}。"
            f"交付质量：{'达到' if delivery_met else '未达到'}。"
        )
        if not complete or invalid or pending or not resolve_met or not delivery_met:
            lines.append("质量目标未全部达到。")
    lines.append("第二种目录布局只说明遮蔽规则，不是真实外仓验证。")
    lines.append("")
    return "\n".join(lines)


def _run_cell(
    mapped: MappedTask,
    *,
    mode: str,
    repeat: int,
    repo: Path,
    base_sha: str,
    profile: RepoProfile,
    out: Path,
    model: str,
    image_id: str,
    harness_sha: str,
    resolve_fn: Callable[..., Any] | None,
    score_fn: Callable[..., dict[str, Any]] | None,
    calibrate_fn: Callable[..., Calibration] | None,
    client_factory: Callable[[], Any] | None,
    client_box: list[Any],
    checks: Any,
    progress: Any | None = None,
) -> dict[str, Any]:
    cell = out / mapped.task_id / str(repeat)
    if cell.exists():
        raise TaskMapError(f"refusing to overwrite {cell}")
    excluded = (mapped.target_file,) if mode == VIEW_AUTONOMOUS else ()
    view = build_public_view(mode, excluded)
    try:
        if calibrate_fn is None:
            from eval.resolve_score import calibrate as calibrate_fn  # noqa: PLC0415
        if checks is None and calibrate_fn.__module__.endswith("resolve_score"):
            checks = _live_checks(profile, image_id)
        if progress is not None:
            progress.note(f"calibrating {mapped.task_id}")
        calibration = calibrate_fn(repo, base_sha, profile, mapped, checks)
    except Exception as exc:
        return _failed(f"{type(exc).__name__}: {exc}")
    (out / "scores").mkdir(exist_ok=True)
    (out / "scores" / f"{mapped.task_id}-{repeat}-calibration.json").write_text(
        json.dumps({"status": calibration.status, "reason": calibration.reason}, ensure_ascii=False),
        encoding="utf-8",
    )
    if calibration.status != "READY":
        return {
            "score": calibration.status,
            "reason": calibration.reason,
            "host_status": None,
            "repro_valid": False,
            "repro_review": "not_frozen",
            "candidate_hash": None,
            "replay": None,
            "target": "na",
            "gold": "na",
            "new_regressions": 0,
            "attempts": 0,
            "tokens": 0,
            "duration_s": 0,
            "hidden_pass": False,
            "first_hidden": None,
            "final_hidden": None,
            "false_reject": False,
        }
    try:
        if resolve_fn is None:
            if client_box[0] is None:
                client_box[0] = _live_client(client_factory)
            _live_resolve(
                repo=repo,
                base_sha=base_sha,
                profile=profile,
                issue=mapped.issue,
                view=view,
                out=cell,
                model=model,
                client=client_box[0],
                harness_sha=harness_sha,
                progress=progress,
            )
        else:
            resolve_fn(
                repo=repo,
                base_sha=base_sha,
                profile=profile,
                issue=mapped.issue,
                view=view,
                out=cell,
                model=model,
                harness_sha=harness_sha,
            )
        if progress is not None:
            progress.note(f"scoring {mapped.task_id}")
        if score_fn is None:
            scored = score_sealed_run(
                repo,
                cell,
                base_sha,
                profile,
                mapped,
                calibration,
                checks,
            )
        else:
            scored = score_fn(
                repo=repo,
                bundle=cell,
                base_sha=base_sha,
                profile=profile,
                mapped=mapped,
                calibration=calibration,
                checks=checks,
            )
    except Exception as exc:
        return _failed(f"{type(exc).__name__}: {exc}")
    scored["_client"] = client_box[0]
    (out / "scores" / f"{mapped.task_id}-{repeat}.json").write_text(
        json.dumps(scored, ensure_ascii=False, default=str),
        encoding="utf-8",
    )
    return scored


def _live_checks(profile: RepoProfile, image_id: str) -> Any:
    from resolver.checks import CheckCollector, resolve_image_id  # noqa: PLC0415

    pinned = image_id or resolve_image_id(profile)
    return CheckCollector(profile, image_id=pinned)


def _live_client(factory: Callable[[], Any] | None) -> Any:
    if factory is not None:
        return factory()
    from agent.client import create_client  # noqa: PLC0415

    return create_client()


def _live_resolve(**kwargs: Any) -> None:
    from resolver.budget import SharedBudget  # noqa: PLC0415
    from resolver.contracts import ResolveRequest  # noqa: PLC0415
    from resolver.controller import resolve  # noqa: PLC0415
    from resolver.workspace import open_workspace  # noqa: PLC0415

    profile = kwargs["profile"]
    request = ResolveRequest(
        issue=kwargs["issue"],
        base_sha=kwargs["base_sha"],
        profile=profile,
        view=kwargs["view"].name,
    )
    with open_workspace(
        kwargs["repo"],
        kwargs["base_sha"],
        profile,
        out=kwargs["out"],
        view=kwargs["view"],
    ) as work:
        resolve(
            request,
            work,
            kwargs["client"],
            model=kwargs["model"],
            budget=SharedBudget(profile.budget),
            harness_sha=kwargs["harness_sha"],
            progress=kwargs.get("progress"),
        )


def _failed(reason: str) -> dict[str, Any]:
    return {
        "score": SCORE_ERROR,
        "reason": reason,
        "host_status": None,
        "repro_valid": False,
        "repro_review": "not_frozen",
        "candidate_hash": None,
        "replay": None,
        "target": "na",
        "gold": "na",
        "new_regressions": 0,
        "attempts": 0,
        "tokens": 0,
        "duration_s": None,
        "hidden_pass": False,
        "first_hidden": None,
        "final_hidden": None,
        "false_reject": False,
    }


def _public_row(row: Mapping[str, Any], *, task_id: str, mode: str, repeat: int) -> dict[str, Any]:
    public = dict(row)
    public.pop("_client", None)
    public.update(task_id=task_id, mode=mode, repeat=repeat)
    public["status"] = public.get("score")
    for key, default in (
        ("repro_valid", False),
        ("candidate_hash", None),
        ("replay", None),
        ("target", "na"),
        ("gold", "na"),
        ("new_regressions", 0),
        ("attempts", 0),
        ("tokens", 0),
        ("duration_s", None),
        ("reason", public.get("score")),
    ):
        public.setdefault(key, default)
    return public


def _append_result(out: Path, row: Mapping[str, Any]) -> None:
    with (out / "results.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")


def _write_summary(out: Path, rows: Sequence[Mapping[str, Any]], planned: int, manifest: Mapping[str, Any]) -> None:
    (out / "summary.md").write_text(render_summary(rows, planned, manifest), encoding="utf-8")


def _ratio(numerator: int, denominator: int) -> str:
    if denominator <= 0:
        return "N/A"
    return f"{numerator}/{denominator}"


def _cost(tokens: int, resolved: int) -> str:
    if resolved <= 0:
        return "N/A"
    return str(tokens // resolved)
