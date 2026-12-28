"""Real 002/011 scoring boundaries. These patches are not shown to a model."""

from __future__ import annotations

from pathlib import Path

import pytest

from eval.resolve_score import SCORE_RESOLVED, SCORE_UNRESOLVED, calibrate, score_candidate
from eval.resolve_tasks import map_task
from eval.runner import get_task
from resolver.checks import CheckCollector, resolve_image_id
from resolver.contracts import load_profile
from resolver.workspace import open_workspace
from sandbox.image import run_docker

pytestmark = pytest.mark.docker

HARNESS_ROOT = Path(__file__).resolve().parents[2]
PROFILE_PATH = HARNESS_ROOT / "profiles" / "benchmark.toml"
BENCHMARK = HARNESS_ROOT.parent / "issue-pilot-benchmark"
BENCHMARK_SHA = "f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7"


def _patch(profile, edit):
    with open_workspace(BENCHMARK, BENCHMARK_SHA, profile, out=None) as work:
        edit(work.edit)
        return work.export_checked_diff()


def _replace(root: Path, relative: str, old: str, new: str) -> None:
    path = root.joinpath(*relative.split("/"))
    text = path.read_text(encoding="utf-8")
    if old not in text:
        raise AssertionError(f"{relative} does not contain the expected text")
    path.write_text(text.replace(old, new, 1), encoding="utf-8", newline="\n")


def test_observer_imports_in_the_sandbox_image(docker_preflight) -> None:
    profile = load_profile(PROFILE_PATH)
    proc = run_docker(
        ["run", "--rm", profile.image, "python", "-c", "import issue_pilot_observer"],
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr


def test_score_002_and_011_patches(docker_preflight) -> None:
    profile = load_profile(PROFILE_PATH)
    checks = CheckCollector(profile, image_id=resolve_image_id(profile))
    before = _git_status()
    calc = map_task(get_task("issue-002"), profile.test_roots)
    orders = map_task(get_task("issue-011"), profile.test_roots)
    calc_base = calibrate(BENCHMARK, BENCHMARK_SHA, profile, calc, checks)
    order_base = calibrate(BENCHMARK, BENCHMARK_SHA, profile, orders, checks)
    assert calc_base.status == "READY", calc_base.reason
    assert order_base.status == "READY", order_base.reason

    correct = _patch(
        profile,
        lambda root: _replace(
            root, "app/calculator.py", "return sum(range(start, end))", "return sum(range(start, end + 1))"
        ),
    )
    broken = _patch(
        profile,
        lambda root: (
            _replace(
                root, "app/calculator.py", "return sum(range(start, end))", "return sum(range(start, end + 1))"
            ),
            _replace(root, "app/calculator.py", "return sum(nums) / len(nums)", "return 0"),
        ),
    )
    coupon = _patch(
        profile,
        lambda root: _replace(
            root,
            "app/orders.py",
            "        total = pricing.apply_coupon(total, coupon)\n        total = pricing.apply_coupon(total, coupon)\n",
            "        total = pricing.apply_coupon(total, coupon)\n",
        ),
    )

    correct_score = score_candidate(
        BENCHMARK, BENCHMARK_SHA, profile, correct, calc_base, checks, calc,
        delivered=True, replay_status="REPLAY_PASS",
    )
    broken_score = score_candidate(
        BENCHMARK, BENCHMARK_SHA, profile, broken, calc_base, checks, calc,
        delivered=True, replay_status="REPLAY_PASS",
    )
    coupon_score = score_candidate(
        BENCHMARK, BENCHMARK_SHA, profile, coupon, order_base, checks, orders,
        delivered=True, replay_status="REPLAY_PASS",
    )
    assert correct_score["score"] == SCORE_RESOLVED, correct_score
    assert broken_score["score"] == SCORE_UNRESOLVED, broken_score
    assert broken_score["new_regressions"] > 0 or broken_score["target"] != "pass"
    assert coupon_score["score"] == SCORE_UNRESOLVED, coupon_score
    assert coupon_score["gold"] == "fail"
    assert coupon_score["target"] == "pass"
    assert not (BENCHMARK / "tests" / "_gold").exists()
    assert _git_status() == before


def _git_status() -> bytes:
    import subprocess

    proc = subprocess.run(
        ["git", "-C", str(BENCHMARK), "status", "--porcelain"],
        check=True,
        capture_output=True,
    )
    return proc.stdout
