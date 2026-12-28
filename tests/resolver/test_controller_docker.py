"""Scripted resolver flows against Benchmark v4 in Docker."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from resolver.budget import SharedBudget
from resolver.checks import CheckCollector, resolve_image_id
from resolver.contracts import VIEW_LOCAL, ResolveRequest, load_profile
from resolver.controller import resolve
from resolver.workspace import open_workspace
from fakes import FakeClient, ToolCall, tool_response

HARNESS_ROOT = Path(__file__).resolve().parents[2]
PROFILE_PATH = HARNESS_ROOT / "profiles" / "benchmark.toml"
BENCHMARK = HARNESS_ROOT.parent / "issue-pilot-benchmark"
BENCHMARK_SHA = "f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7"

SUM_TARGET = "tests/_resolver/test_repro.py::test_sum_contract"
SUM_SOURCE = '''from fastapi.testclient import TestClient
from app.main import app

def test_sum_contract():
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/calc/sum", params={"start": 1, "end": 5})
        assert response.status_code == 200
        assert response.json()["result"] == 15, "sum_1_to_5"
'''

COUPON = "tests/_resolver/test_repro.py::test_coupon_once"
STOCK = "tests/_resolver/test_repro.py::test_stock_restored"
ORDER_SOURCE = '''from fastapi.testclient import TestClient
from app.main import app

def _token(client):
    response = client.post("/auth/login", json={"email": "alice@example.com", "password": "alicepass1"})
    assert response.status_code == 200
    return response.json()["access_token"]

def test_coupon_once():
    with TestClient(app, raise_server_exceptions=False) as client:
        token = _token(client)
        response = client.post(
            "/orders",
            json={"items": [{"sku": "widget", "price": 10.0, "qty": 1}], "coupon": "SAVE10"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200
        assert response.json()["total"] == 9.0, "coupon_once"

def test_stock_restored():
    with TestClient(app, raise_server_exceptions=False) as client:
        token = _token(client)
        before = client.get("/inventory/widget").json()["stock"]
        created = client.post(
            "/orders",
            json={"items": [{"sku": "widget", "price": 10.0, "qty": 1}]},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert created.status_code == 200
        assert client.get("/inventory/widget").json()["stock"] == before - 1
        refunded = client.post(
            f"/orders/{created.json()['id']}/refund",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert refunded.status_code == 200
        assert refunded.json()["refunded"] is True
        assert client.get("/inventory/widget").json()["stock"] == before, "stock_restored"
'''

DUP_COUPON = """        total = pricing.apply_coupon(total, coupon)
        total = pricing.apply_coupon(total, coupon)"""
ONCE_COUPON = """        total = pricing.apply_coupon(total, coupon)"""
REFUND_OLD = '''    payments.refund(order)
    order["status"] = "refunded"'''
REFUND_NEW = '''    payments.refund(order)
    order["status"] = "refunded"
    from app import inventory
    for item in order.get("items") or []:
        inventory.release(item.get("sku") or "widget", int(item.get("qty", 1)))'''


def _benchmark_ready() -> bool:
    if not (BENCHMARK / ".git").exists():
        return False
    proc = subprocess.run(
        ["git", "-C", str(BENCHMARK), "cat-file", "-t", BENCHMARK_SHA],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


def _profile_with(**budget_overrides):
    profile = load_profile(PROFILE_PATH)
    payload = PROFILE_PATH.read_text(encoding="utf-8")
    for key, value in budget_overrides.items():
        payload = payload.replace(f"{key} = {getattr(profile.budget, key)}", f"{key} = {value}")
    from resolver.contracts import parse_profile_bytes

    rewritten = parse_profile_bytes(payload.encode("utf-8"))
    for key, value in budget_overrides.items():
        if getattr(rewritten.budget, key) != value:
            raise AssertionError(f"budget.{key} is {getattr(rewritten.budget, key)!r}")
    return rewritten


def _011_repro() -> dict:
    return {
        "source": ORDER_SOURCE,
        "targets": [COUPON, STOCK],
        "controls": [],
        "evidence": {
            COUPON: "SAVE10 on a 10 dollar item should charge 9 once",
            STOCK: "cancelling a purchase should restore warehouse stock",
        },
        "markers": {
            COUPON: {"message": "coupon_once"},
            STOCK: {"message": "stock_restored"},
        },
    }


def _repo_fingerprint(repo: Path) -> tuple[bytes, bytes, bytes]:
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"])
    index = subprocess.check_output(["git", "-C", str(repo), "ls-files", "--stage", "-z"])
    status = subprocess.check_output(
        ["git", "-C", str(repo), "status", "--porcelain=v1", "-z", "--untracked-files=all"]
    )
    return head, index, status


@pytest.mark.docker
def test_scripted_issue_002(docker_preflight, tmp_path: Path) -> None:
    if not _benchmark_ready():
        pytest.skip("benchmark v4 checkout is missing")
    profile = load_profile(PROFILE_PATH)
    image_id = resolve_image_id(profile)
    before = _repo_fingerprint(BENCHMARK)
    out = tmp_path / "run-002"
    client = FakeClient([
        tool_response(ToolCall("r1", "submit_repro", {
            "source": SUM_SOURCE,
            "targets": [SUM_TARGET],
            "controls": [],
            "evidence": {SUM_TARGET: "start=1 end=5 expected 15"},
            "markers": {SUM_TARGET: {"message": "sum_1_to_5"}},
        })),
        tool_response(ToolCall("e1", "edit_file", {
            "path": "app/calculator.py",
            "old_str": "return sum(range(start, end))",
            "new_str": "return sum(range(start, end + 1))",
        })),
        tool_response(ToolCall("s1", "submit_patch", {})),
    ])
    req = ResolveRequest(
        issue="/calc/sum?start=1&end=5 returns 10, expected 15",
        base_sha=BENCHMARK_SHA,
        profile=profile,
        view=VIEW_LOCAL,
    )
    with open_workspace(BENCHMARK, BENCHMARK_SHA, profile, out=out) as work:
        checks = CheckCollector(profile, image_id=image_id, work_root=work.temp_root)
        result = resolve(req, work, client, model="scripted", checks=checks, budget=SharedBudget(profile.budget))
    assert _repo_fingerprint(BENCHMARK) == before
    assert result.status == "VERIFIED", result.reason
    assert (out / "fix.patch").is_file()
    proc = subprocess.run(
        [sys.executable, str(HARNESS_ROOT / "cli.py"), "verify", "--repo", str(BENCHMARK), "--run", str(out)],
        cwd=HARNESS_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.docker
def test_scripted_issue_011_partial_then_retry(docker_preflight, tmp_path: Path) -> None:
    if not _benchmark_ready():
        pytest.skip("benchmark v4 checkout is missing")
    profile = load_profile(PROFILE_PATH)
    image_id = resolve_image_id(profile)
    before = _repo_fingerprint(BENCHMARK)
    out = tmp_path / "run-011"
    repro = {
        "source": ORDER_SOURCE,
        "targets": [COUPON, STOCK],
        "controls": [],
        "evidence": {
            COUPON: "SAVE10 on a 10 dollar item should charge 9 once",
            STOCK: "cancelling a purchase should restore warehouse stock",
        },
        "markers": {
            COUPON: {"message": "coupon_once"},
            STOCK: {"message": "stock_restored"},
        },
    }
    client = FakeClient([
        tool_response(ToolCall("r1", "submit_repro", repro)),
        tool_response(ToolCall("e1", "edit_file", {
            "path": "app/orders.py",
            "old_str": DUP_COUPON,
            "new_str": ONCE_COUPON,
        })),
        tool_response(ToolCall("s1", "submit_patch", {})),
        tool_response(ToolCall("e2", "edit_file", {
            "path": "app/orders.py",
            "old_str": REFUND_OLD,
            "new_str": REFUND_NEW,
        })),
        tool_response(ToolCall("s2", "submit_patch", {})),
    ])
    req = ResolveRequest(
        issue="The promotional code knocked the price down twice, and after I cancelled the purchase the item was still gone from the warehouse.",
        base_sha=BENCHMARK_SHA,
        profile=profile,
        view=VIEW_LOCAL,
    )
    with open_workspace(BENCHMARK, BENCHMARK_SHA, profile, out=out) as work:
        checks = CheckCollector(profile, image_id=image_id, work_root=work.temp_root)
        result = resolve(req, work, client, model="scripted", checks=checks, budget=SharedBudget(profile.budget))
    assert _repo_fingerprint(BENCHMARK) == before
    assert (out / "attempts" / "01.patch").is_file()
    first = (out / "attempts" / "01.patch").read_text(encoding="utf-8")
    assert "apply_coupon" in first
    assert "inventory.release" not in first
    assert result.status == "VERIFIED", result.reason
    second = (out / "attempts" / "02.patch").read_bytes()
    assert (out / "fix.patch").read_bytes() == second
    assert b"inventory.release" in second


@pytest.mark.docker
def test_scripted_issue_011_stops_when_patch_attempts_is_one(docker_preflight, tmp_path: Path) -> None:
    if not _benchmark_ready():
        pytest.skip("benchmark v4 checkout is missing")
    profile = _profile_with(patch_attempts=1)
    image_id = resolve_image_id(profile)
    before = _repo_fingerprint(BENCHMARK)
    out = tmp_path / "run-011-once"
    client = FakeClient([
        tool_response(ToolCall("r1", "submit_repro", _011_repro())),
        tool_response(ToolCall("e1", "edit_file", {
            "path": "app/orders.py",
            "old_str": DUP_COUPON,
            "new_str": ONCE_COUPON,
        })),
        tool_response(ToolCall("s1", "submit_patch", {})),
    ])
    req = ResolveRequest(
        issue="The promotional code knocked the price down twice, and after I cancelled the purchase the item was still gone from the warehouse.",
        base_sha=BENCHMARK_SHA,
        profile=profile,
        view=VIEW_LOCAL,
    )
    with open_workspace(BENCHMARK, BENCHMARK_SHA, profile, out=out) as work:
        checks = CheckCollector(profile, image_id=image_id, work_root=work.temp_root)
        result = resolve(req, work, client, model="scripted", checks=checks, budget=SharedBudget(profile.budget))
    assert _repo_fingerprint(BENCHMARK) == before
    assert result.status == "FAILED"
    assert result.reason == "REPRO_STILL_FAILS"
    assert result.exit_code == 1
    assert (out / "attempts" / "01.patch").is_file()
    assert not (out / "attempts" / "02.patch").exists()
    assert not (out / "fix.patch").exists()
    checks_text = (out / "attempts" / "01.checks.json").read_text(encoding="utf-8")
    assert STOCK in checks_text


@pytest.mark.docker
def test_scripted_issue_011_no_progress_on_identical_retry(docker_preflight, tmp_path: Path) -> None:
    if not _benchmark_ready():
        pytest.skip("benchmark v4 checkout is missing")
    profile = load_profile(PROFILE_PATH)
    image_id = resolve_image_id(profile)
    before = _repo_fingerprint(BENCHMARK)
    out = tmp_path / "run-011-noprogress"
    client = FakeClient([
        tool_response(ToolCall("r1", "submit_repro", _011_repro())),
        tool_response(ToolCall("e1", "edit_file", {
            "path": "app/orders.py",
            "old_str": DUP_COUPON,
            "new_str": ONCE_COUPON,
        })),
        tool_response(ToolCall("s1", "submit_patch", {})),
        tool_response(ToolCall("s2", "submit_patch", {})),
    ])
    req = ResolveRequest(
        issue="The promotional code knocked the price down twice, and after I cancelled the purchase the item was still gone from the warehouse.",
        base_sha=BENCHMARK_SHA,
        profile=profile,
        view=VIEW_LOCAL,
    )
    with open_workspace(BENCHMARK, BENCHMARK_SHA, profile, out=out) as work:
        checks = CheckCollector(profile, image_id=image_id, work_root=work.temp_root)
        result = resolve(req, work, client, model="scripted", checks=checks, budget=SharedBudget(profile.budget))
        invocations = list(checks.invocations)
    assert _repo_fingerprint(BENCHMARK) == before
    assert result.status == "FAILED"
    assert result.reason == "NO_PROGRESS"
    assert result.exit_code == 1
    assert (out / "attempts" / "01.patch").read_bytes() == (out / "attempts" / "02.patch").read_bytes()
    assert not (out / "fix.patch").exists()
    # Prepare uses regression+lint, freeze uses repro, first verify uses collect=3.
    # A second verify would add another collect of 3 checks.
    kinds = [item["kind"] for item in invocations]
    assert kinds.count("repro") == 2
    assert kinds.count("regression") == 2
    assert kinds.count("lint") == 2
