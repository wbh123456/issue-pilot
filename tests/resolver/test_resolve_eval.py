"""Day 3 views, replay rules, and independent scoring decisions."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from eval.resolve_runner import batch_exit_code, render_summary, run_resolve_bench
from eval.resolve_score import (
    SCORE_ERROR,
    SCORE_INVALID,
    SCORE_RESOLVED,
    SCORE_UNRESOLVED,
    classify_baseline,
    judge_hidden,
)
from eval.resolve_tasks import TaskMapError, map_task, select_tasks, unique_target_file
from eval.runner import load_dataset
from resolver.artifacts import load_verified_bundle
from resolver.budget import SharedBudget
from resolver.contracts import (
    VIEW_ASSISTED,
    VIEW_AUTONOMOUS,
    VIEW_LOCAL,
    CheckResult,
    PhaseRecord,
    ResolveRequest,
    build_public_view,
    load_profile,
    parse_profile_bytes,
)
from resolver.controller import repro_prompt, resolve
from resolver.tools import ResolverTools, parse_repro_submission
from resolver.workspace import WorkspaceError, assert_sealed_view, open_workspace, resolve_base
from fakes import FakeChecks, FakeClient, ToolCall, node, tool_response

HARNESS_ROOT = Path(__file__).resolve().parents[2]
PROFILE_PATH = HARNESS_ROOT / "profiles" / "benchmark.toml"
SECRET = "SECRET_HIDDEN_TARGET"
TARGET = "tests/_resolver/test_repro.py::test_value"
PUBLIC = "tests/test_calc.py::test_ok"
REPRO_SOURCE = (
    "def test_value():\n"
    "    from app.calc import VALUE\n"
    "    assert VALUE == 2, 'value_is_two'\n"
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _repo(tmp_path: Path, *, layout: str = "app") -> Path:
    repo = tmp_path / "src"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "core.autocrlf", "false")
    if layout == "app":
        (repo / "app").mkdir()
        (repo / "tests").mkdir()
        (repo / "app" / "calc.py").write_text("VALUE = 1\n", encoding="utf-8")
        (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
        (repo / "tests" / "test_calc.py").write_text(
            f"def test_ok():\n    assert '{SECRET}' == 'hidden'\n",
            encoding="utf-8",
        )
    else:
        (repo / "src" / "app").mkdir(parents=True)
        (repo / "src" / "tests").mkdir(parents=True)
        (repo / "src" / "app" / "widget.py").write_text("VALUE = 1\n", encoding="utf-8")
        (repo / "src" / "tests" / "test_widget.py").write_text(
            f"def test_widget():\n    assert '{SECRET}' == 'hidden'\n",
            encoding="utf-8",
        )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    return repo


def _profile():
    return load_profile(PROFILE_PATH)


def _src_profile():
    raw = """
schema_version = 1
image = "issue-pilot-sandbox:py312"
source_roots = ["src/app"]
test_roots = ["src/tests"]
python_paths = ["."]
regression_argv = ["pytest", "src/tests", "-q"]
lint_argv = ["ruff", "check", "src/app", "--output-format=json", "--no-cache"]

[budget]
model_calls = 2
total_tokens = 1000
wall_seconds = 30
command_seconds = 10
repro_submissions = 1
patch_attempts = 1
""".encode("utf-8")
    return parse_profile_bytes(raw)


def _repro_args() -> dict:
    return {
        "source": REPRO_SOURCE,
        "targets": [TARGET],
        "controls": [],
        "evidence": {TARGET: "VALUE should be 2"},
        "markers": {TARGET: {"message": "value_is_two"}},
    }


def _status(repo: Path) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        check=True,
        capture_output=True,
    )
    return proc.stdout


def _result(nodes: dict[str, str], *, kind: str, complete: bool = True) -> CheckResult:
    reports = []
    failures = {}
    fingerprints = {}
    for nodeid, status in nodes.items():
        if status == "PASS":
            reports.append(node(nodeid, "PASS"))
        elif status == "SKIP":
            from resolver.contracts import NodeReport

            reports.append(
                NodeReport(
                    nodeid,
                    PhaseRecord("passed"),
                    PhaseRecord("skipped"),
                    PhaseRecord("passed"),
                )
            )
        else:
            reports.append(node(nodeid, "FAIL", "same-failure"))
            fingerprints[nodeid] = "call|AssertionError|test|same-failure"
            failures[nodeid] = fingerprints[nodeid]
    return CheckResult(
        nodes=dict(nodes),
        failures=failures,
        lint=(),
        complete=complete,
        collected=tuple(nodes),
        reports=tuple(reports),
        exit_code=0 if all(status == "PASS" for status in nodes.values()) else 1,
        kind=kind,
        fingerprints=fingerprints,
    )


def test_prompts_do_not_use_a_benchmark_answer() -> None:
    for view in (VIEW_LOCAL, VIEW_ASSISTED, VIEW_AUTONOMOUS):
        text = repro_prompt(view)
        assert "sum_1_to_5" not in text
        assert "test_calculator" not in text
        assert "issue-002" not in text
        assert "behavior_marker" in text


def test_autonomous_view_hides_the_target_before_the_index(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = _profile()
    original = (repo / "tests" / "test_calc.py").read_bytes()
    view = build_public_view(VIEW_AUTONOMOUS, ["tests/test_calc.py"])
    with open_workspace(repo, sha, profile, out=None, view=view) as work:
        paths = {item["path"] for item in work.entries}
        assert "tests/test_calc.py" not in paths
        assert not (work.base / "tests" / "test_calc.py").exists()
        assert not (work.edit / "tests" / "test_calc.py").exists()
        assert all(SECRET.encode() not in blob for blob in work.blobs.values())
        listed = subprocess.run(
            ["git", "-C", str(work.edit), "ls-files"],
            check=True,
            capture_output=True,
        )
        assert b"test_calc.py" not in listed.stdout
        history = subprocess.run(
            ["git", "-C", str(work.edit), "log", "--all", "--", "tests/test_calc.py"],
            check=False,
            capture_output=True,
        )
        assert SECRET.encode() not in history.stdout
        assert SECRET.encode() not in history.stderr
        assert b"test_calc.py" not in history.stdout
        tools = ResolverTools(
            work,
            profile,
            checks=FakeChecks(),
            budget=SharedBudget(profile.budget),
            phase="REPRODUCE",
            view_name=VIEW_AUTONOMOUS,
        )
        assert SECRET not in tools.dispatch("grep_code", {"query": SECRET}).text
        assert "not found" in tools.dispatch("read_file", {"path": "tests/test_calc.py"}).text.lower()
        masked_hash = work.view_sha256
    with open_workspace(repo, sha, profile, out=None) as plain:
        assert plain.view_sha256 != masked_hash
        assert "tests/test_calc.py" in {item["path"] for item in plain.entries}
    assert (repo / "tests" / "test_calc.py").read_bytes() == original
    assert _status(repo) == b""


def test_masked_patch_applies_to_the_full_tree_without_its_digest(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = _profile()
    view = build_public_view(VIEW_AUTONOMOUS, ["tests/test_calc.py"])
    with open_workspace(repo, sha, profile, out=tmp_path / "masked", view=view) as masked:
        path = masked.edit / "app" / "calc.py"
        path.write_text(path.read_text(encoding="utf-8").replace("VALUE = 1", "VALUE = 2"), encoding="utf-8")
        patch = masked.export_checked_diff()
    with open_workspace(repo, sha, profile, out=None) as full:
        with pytest.raises(WorkspaceError, match="tree digest"):
            with full.apply_checked(patch):
                pass
        with full.apply_checked(patch, require_tree_digest=False) as restored:
            assert "VALUE = 2" in (restored / "app" / "calc.py").read_text(encoding="utf-8")
            assert (restored / "tests" / "test_calc.py").is_file()
    assert _status(repo) == b""


def test_src_layout_exclusion_stays_inside_the_copy(tmp_path: Path) -> None:
    repo = _repo(tmp_path, layout="src")
    sha = resolve_base(repo, "HEAD")
    profile = _src_profile()
    view = build_public_view(VIEW_AUTONOMOUS, ["src/tests/test_widget.py"])
    with open_workspace(repo, sha, profile, out=None, view=view) as work:
        assert not (work.edit / "src" / "tests" / "test_widget.py").exists()
        assert (work.edit / "src" / "app" / "widget.py").is_file()
        assert SECRET.encode() not in (work.edit / "src" / "app" / "widget.py").read_bytes()
    assert (repo / "src" / "tests" / "test_widget.py").is_file()
    assert _status(repo) == b""


def test_assisted_reference_and_autonomous_rejection(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = _profile()
    reference = {
        "source": "",
        "targets": [],
        "references": [PUBLIC],
        "controls": [],
        "evidence": {PUBLIC: "the public check already fails"},
        "markers": {},
    }
    with pytest.raises(ValueError, match="references"):
        parse_repro_submission(reference)
    spec = parse_repro_submission(reference, allow_references=True)
    assert spec.source is None
    assert spec.targets == (PUBLIC,)

    out = tmp_path / "assisted"
    client = FakeClient([
        tool_response(ToolCall("r1", "submit_repro", reference)),
        tool_response(ToolCall("e1", "edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"})),
        tool_response(ToolCall("s1", "submit_patch", {})),
    ])
    request = ResolveRequest(issue="VALUE should be 2", base_sha=sha, profile=profile, view=VIEW_ASSISTED)
    with open_workspace(repo, sha, profile, out=out, view=build_public_view(VIEW_ASSISTED)) as work:
        result = resolve(request, work, client, model="scripted", checks=FakeChecks(), budget=SharedBudget(profile.budget))
    assert result.status == "VERIFIED"
    loaded = load_verified_bundle(out)
    assert loaded.manifest["referenced_tests"][0]["path"] == "tests/test_calc.py"
    assert loaded.manifest["referenced_tests"][0]["sha256"]

    hidden = tmp_path / "auto-reject"
    reject_client = FakeClient([
        tool_response(ToolCall("r1", "submit_repro", reference)),
        tool_response(ToolCall("r2", "submit_repro", reference)),
    ])
    auto = ResolveRequest(issue="VALUE should be 2", base_sha=sha, profile=profile, view=VIEW_AUTONOMOUS)
    with open_workspace(
        repo, sha, profile, out=hidden, view=build_public_view(VIEW_AUTONOMOUS, ["tests/test_calc.py"])
    ) as work:
        rejected = resolve(
            auto, work, reject_client, model="scripted", checks=FakeChecks(), budget=SharedBudget(profile.budget)
        )
    assert rejected.status == "NEEDS_HUMAN"
    assert rejected.reason == "REPRO_FAILED"


def test_autonomous_bundle_keeps_replay_rules_and_rejects_tampering(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = _profile()
    out = tmp_path / "auto"
    client = FakeClient([
        tool_response(ToolCall("r1", "submit_repro", _repro_args())),
        tool_response(ToolCall("e1", "edit_file", {"path": "app/calc.py", "old_str": "VALUE = 1", "new_str": "VALUE = 2"})),
        tool_response(ToolCall("s1", "submit_patch", {})),
    ])
    view = build_public_view(VIEW_AUTONOMOUS, ["tests/test_calc.py"])
    request = ResolveRequest(issue="VALUE should be 2", base_sha=sha, profile=profile, view=VIEW_AUTONOMOUS)
    with open_workspace(repo, sha, profile, out=out, view=view) as work:
        result = resolve(request, work, client, model="scripted", checks=FakeChecks(), budget=SharedBudget(profile.budget))
    assert result.status == "VERIFIED"
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["excluded_paths"] == ["tests/test_calc.py"]
    report = (out / "report.md").read_text(encoding="utf-8")
    trace = (out / "trace.jsonl").read_text(encoding="utf-8")
    assert SECRET not in report
    assert SECRET not in trace
    assert SECRET not in (out / "manifest.json").read_text(encoding="utf-8")
    loaded = load_verified_bundle(out)
    assert loaded.manifest["view"] == VIEW_AUTONOMOUS
    with open_workspace(repo, sha, profile, out=None, view=view) as work:
        assert_sealed_view(work, manifest)
        tampered = dict(manifest)
        tampered["excluded_hashes"] = {"tests/test_calc.py": "0" * 64}
        with pytest.raises(WorkspaceError, match="referenced test hashes"):
            assert_sealed_view(work, tampered)
    copied = tmp_path / "broken"
    shutil.copytree(out, copied)
    broken = json.loads((copied / "manifest.json").read_text(encoding="utf-8"))
    broken.pop("excluded_hashes")
    (copied / "manifest.json").write_text(json.dumps(broken), encoding="utf-8")
    with pytest.raises(Exception, match="excluded hashes"):
        load_verified_bundle(copied)


def test_view_mismatch_does_not_call_the_model(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = _profile()
    client = FakeClient([])
    request = ResolveRequest(issue="VALUE should be 2", base_sha=sha, profile=profile, view=VIEW_AUTONOMOUS)
    with open_workspace(repo, sha, profile, out=tmp_path / "out") as work:
        result = resolve(request, work, client, model="scripted", checks=FakeChecks())
    assert result.status == "INFRA_ERROR"
    assert result.reason == "VIEW_MISMATCH"
    assert client.calls == []


def test_dataset_targets_are_unique_and_cross_split() -> None:
    profile = _profile()
    dataset = load_dataset()
    for task in dataset:
        mapped = map_task(task, profile.test_roots)
        assert mapped.target_file.startswith("tests/")
    selected = select_tasks(dataset, split=None, task_ids=["issue-001", "issue-008"])
    assert [task["id"] for task in selected] == ["issue-001", "issue-008"]
    assert [task["split"] for task in selected] == ["smoke", "hard"]
    with pytest.raises(TaskMapError, match="not in split"):
        select_tasks(dataset, split="smoke", task_ids=["issue-008"])
    with pytest.raises(TaskMapError, match="exactly one file"):
        unique_target_file("pytest tests/a.py tests/b.py -q", profile.test_roots)
    assert len(select_tasks(dataset, split="all", task_ids=None)) == len(dataset)


def test_scoring_boundaries_for_pass_regression_and_gold() -> None:
    public_before = _result(
        {
            "tests/test_calculator.py::test_sum_range_is_not_exclusive_end": "FAIL",
            "tests/test_calculator.py::test_average_basic": "PASS",
            "tests/test_orders_coupon_refund.py::test_save10_on_a_ten_dollar_item_is_nine": "FAIL",
        },
        kind="regression",
    )
    target_before = _result(
        {
            "tests/test_calculator.py::test_sum_range_is_not_exclusive_end": "FAIL",
            "tests/test_calculator.py::test_average_basic": "PASS",
        },
        kind="target",
    )
    gold_node = "tests/_gold/test_issue_002.py::test_sum_inclusive_basic"
    passed = judge_hidden(
        before_public=public_before,
        after_public=_result(
            {
                "tests/test_calculator.py::test_sum_range_is_not_exclusive_end": "PASS",
                "tests/test_calculator.py::test_average_basic": "PASS",
                "tests/test_orders_coupon_refund.py::test_save10_on_a_ten_dollar_item_is_nine": "FAIL",
            },
            kind="regression",
        ),
        before_target=target_before,
        after_target=_result(
            {
                "tests/test_calculator.py::test_sum_range_is_not_exclusive_end": "PASS",
                "tests/test_calculator.py::test_average_basic": "PASS",
            },
            kind="target",
        ),
        after_gold=_result({gold_node: "PASS"}, kind="gold"),
        gold_node=gold_node,
        delivered=True,
        replay_status="REPLAY_PASS",
    )
    assert passed["score"] == SCORE_RESOLVED

    broken = judge_hidden(
        before_public=public_before,
        after_public=_result(
            {
                "tests/test_calculator.py::test_sum_range_is_not_exclusive_end": "PASS",
                "tests/test_calculator.py::test_average_basic": "FAIL",
                "tests/test_orders_coupon_refund.py::test_save10_on_a_ten_dollar_item_is_nine": "FAIL",
            },
            kind="regression",
        ),
        before_target=target_before,
        after_target=_result(
            {
                "tests/test_calculator.py::test_sum_range_is_not_exclusive_end": "PASS",
                "tests/test_calculator.py::test_average_basic": "FAIL",
            },
            kind="target",
        ),
        after_gold=_result({gold_node: "PASS"}, kind="gold"),
        gold_node=gold_node,
        delivered=True,
        replay_status="REPLAY_PASS",
    )
    assert broken["score"] == SCORE_UNRESOLVED
    assert broken["new_regressions"] > 0
    assert broken["target"] == "fail"

    coupon_target = _result(
        {"tests/test_orders_coupon_refund.py::test_save10_on_a_ten_dollar_item_is_nine": "FAIL"},
        kind="target",
    )
    partial = judge_hidden(
        before_public=public_before,
        after_public=_result(
            {
                "tests/test_calculator.py::test_sum_range_is_not_exclusive_end": "FAIL",
                "tests/test_calculator.py::test_average_basic": "PASS",
                "tests/test_orders_coupon_refund.py::test_save10_on_a_ten_dollar_item_is_nine": "PASS",
            },
            kind="regression",
        ),
        before_target=coupon_target,
        after_target=_result(
            {"tests/test_orders_coupon_refund.py::test_save10_on_a_ten_dollar_item_is_nine": "PASS"},
            kind="target",
        ),
        after_gold=_result(
            {"tests/_gold/test_issue_011.py::test_coupon_applied_once_and_refund_restores_stock": "FAIL"},
            kind="gold",
        ),
        gold_node="tests/_gold/test_issue_011.py::test_coupon_applied_once_and_refund_restores_stock",
        delivered=True,
        replay_status="REPLAY_PASS",
    )
    assert partial["score"] == SCORE_UNRESOLVED
    assert partial["gold"] == "fail"
    assert partial["target"] == "pass"

    skipped = judge_hidden(
        before_public=public_before,
        after_public=public_before,
        before_target=target_before,
        after_target=_result(
            {
                "tests/test_calculator.py::test_sum_range_is_not_exclusive_end": "PASS",
                "tests/test_calculator.py::test_average_basic": "PASS",
            },
            kind="target",
        ),
        after_gold=_result({gold_node: "SKIP"}, kind="gold"),
        gold_node=gold_node,
        delivered=True,
        replay_status="REPLAY_PASS",
    )
    assert skipped["score"] == SCORE_UNRESOLVED
    assert skipped["reason"] == "GOLD_SKIPPED"

    missing = judge_hidden(
        before_public=public_before,
        after_public=public_before,
        before_target=target_before,
        after_target=target_before,
        after_gold=_result({}, kind="gold"),
        gold_node=gold_node,
        delivered=True,
        replay_status="REPLAY_PASS",
    )
    assert missing["score"] == SCORE_ERROR

    fault = judge_hidden(
        before_public=public_before,
        after_public=_result(dict(public_before.nodes), kind="regression", complete=False),
        before_target=target_before,
        after_target=target_before,
        after_gold=_result({gold_node: "PASS"}, kind="gold"),
        gold_node=gold_node,
        delivered=True,
        replay_status="REPLAY_PASS",
    )
    assert fault["score"] == SCORE_ERROR

    hidden_only = judge_hidden(
        before_public=public_before,
        after_public=passed and _result(
            {
                "tests/test_calculator.py::test_sum_range_is_not_exclusive_end": "PASS",
                "tests/test_calculator.py::test_average_basic": "PASS",
                "tests/test_orders_coupon_refund.py::test_save10_on_a_ten_dollar_item_is_nine": "FAIL",
            },
            kind="regression",
        ),
        before_target=target_before,
        after_target=_result(
            {
                "tests/test_calculator.py::test_sum_range_is_not_exclusive_end": "PASS",
                "tests/test_calculator.py::test_average_basic": "PASS",
            },
            kind="target",
        ),
        after_gold=_result({gold_node: "PASS"}, kind="gold"),
        gold_node=gold_node,
        delivered=False,
        replay_status=None,
    )
    assert hidden_only["score"] == SCORE_UNRESOLVED
    assert hidden_only["reason"] == "NOT_DELIVERED"
    assert hidden_only["false_reject"] is True


def test_baseline_gold_pass_is_invalid() -> None:
    public = _result({"tests/test_calculator.py::test_sum": "FAIL"}, kind="regression")
    target = _result({"tests/test_calculator.py::test_sum": "FAIL"}, kind="target")
    gold = _result({"tests/_gold/test_issue_002.py::test_sum_inclusive_basic": "PASS"}, kind="gold")
    status, reason = classify_baseline(
        public, target, gold, "tests/_gold/test_issue_002.py::test_sum_inclusive_basic"
    )
    assert status == SCORE_INVALID
    assert "passes" in reason


def test_batch_keeps_rows_and_does_not_overwrite(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = _profile()
    task = {
        "id": "issue-002",
        "split": "smoke",
        "issue": "VALUE should be 2",
        "base_commit": sha,
        "repo_path": str(repo),
        "test_command": "pytest tests/test_calc.py -q",
        "gold_file": "test_issue_002.py",
        "gold_test": "test_sum_inclusive_basic",
    }
    seen: list[dict] = []

    def resolve_fn(**kwargs):
        seen.append(kwargs)
        kwargs["out"].mkdir(parents=True)
        (kwargs["out"] / "manifest.json").write_text(
            json.dumps({"status": "FAILED", "reason": "NO_REPRO", "events": [], "usage": {"tokens": 4}}),
            encoding="utf-8",
        )

    def ready(*_args, **_kwargs):
        from eval.resolve_score import Calibration

        return Calibration(status="READY", reason="READY", target_file="tests/test_calc.py", gold_node="n")

    def score_fn(**_kwargs):
        return {
            "score": SCORE_UNRESOLVED,
            "reason": "NO_CANDIDATE",
            "host_status": "FAILED",
            "repro_valid": False,
            "repro_review": "not_frozen",
            "candidate_hash": None,
            "replay": None,
            "target": "na",
            "gold": "na",
            "new_regressions": 0,
            "attempts": 0,
            "tokens": 4,
            "duration_s": 1,
            "hidden_pass": False,
            "first_hidden": None,
            "final_hidden": None,
            "false_reject": False,
        }

    out = tmp_path / "batch"
    code = run_resolve_bench(
        mode="autonomous",
        profile=profile,
        out=out,
        dataset=[task],
        task_ids=["issue-002"],
        repeats=1,
        model="scripted",
        image_id="fake",
        resolve_fn=resolve_fn,
        score_fn=score_fn,
        calibrate_fn=ready,
    )
    assert code == 0
    assert seen[0]["issue"] == "VALUE should be 2"
    assert seen[0]["view"].excluded == ("tests/test_calc.py",)
    assert "test_command" not in seen[0]["issue"]
    row = json.loads((out / "results.jsonl").read_text(encoding="utf-8"))
    assert row["task_id"] == "issue-002"
    assert row["score"] == SCORE_UNRESOLVED
    assert "N/A" in (out / "summary.md").read_text(encoding="utf-8")
    with pytest.raises(TaskMapError, match="already exists"):
        run_resolve_bench(
            mode="autonomous",
            profile=profile,
            out=out,
            dataset=[task],
            task_ids=["issue-002"],
            model="scripted",
            image_id="fake",
            resolve_fn=resolve_fn,
            score_fn=score_fn,
            calibrate_fn=ready,
        )


def test_invalid_task_skips_the_model_and_score_error_exits_3(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    sha = resolve_base(repo, "HEAD")
    profile = _profile()
    task = {
        "id": "issue-002",
        "split": "smoke",
        "issue": "VALUE should be 2",
        "base_commit": sha,
        "repo_path": str(repo),
        "test_command": "pytest tests/test_calc.py -q",
        "gold_file": "test_issue_002.py",
        "gold_test": "test_sum_inclusive_basic",
    }
    called = {"resolve": 0}

    def resolve_fn(**kwargs):
        called["resolve"] += 1
        kwargs["out"].mkdir(parents=True)

    def invalid(*_args, **_kwargs):
        from eval.resolve_score import Calibration

        return Calibration(status=SCORE_INVALID, reason="gold already passes", target_file="t", gold_node="g")

    code = run_resolve_bench(
        mode="assisted",
        profile=profile,
        out=tmp_path / "invalid",
        dataset=[task],
        split="all",
        repeats=1,
        model="scripted",
        image_id="fake",
        resolve_fn=resolve_fn,
        calibrate_fn=invalid,
    )
    assert code == 0
    assert called["resolve"] == 0

    def ready(*_args, **_kwargs):
        from eval.resolve_score import Calibration

        return Calibration(status="READY", reason="READY", target_file="t", gold_node="g")

    def explode(**kwargs):
        kwargs["out"].mkdir(parents=True)
        raise RuntimeError("checker down")

    code = run_resolve_bench(
        mode="autonomous",
        profile=profile,
        out=tmp_path / "fault",
        dataset=[task],
        task_ids=["issue-002"],
        model="scripted",
        image_id="fake",
        resolve_fn=explode,
        calibrate_fn=ready,
    )
    assert code == 3
    assert batch_exit_code([{"score": SCORE_ERROR}], 1) == 3
    text = render_summary(
        [{"score": SCORE_UNRESOLVED, "host_status": None, "attempts": 0, "tokens": 0, "task_id": "x",
          "repeat": 1, "reason": "NO_CANDIDATE", "replay": None, "target": "na", "gold": "na",
          "new_regressions": 0, "repro_valid": False}],
        1,
        {"mode": "autonomous", "tasks": ["x"], "repeats": 1, "budget": {"total_tokens": 1}},
    )
    assert "N/A" in text
