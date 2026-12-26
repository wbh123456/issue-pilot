"""Patch export, bundle integrity, candidate matrix, and CLI replay."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from resolver.artifacts import load_verified_bundle, save_attempt, seal_bundle
from resolver.contracts import (
    CheckResult,
    FailureMarker,
    LintFinding,
    NodeReport,
    Patch,
    PhaseRecord,
    ReproSpec,
    load_profile,
    sha256_bytes,
)
from resolver.verify import compare_lint, compare_regression, compare_repro, decide, validate_repro
from resolver.workspace import WorkspaceError, open_workspace, resolve_base

HARNESS_ROOT = Path(__file__).resolve().parents[2]
PROFILE_PATH = HARNESS_ROOT / "profiles" / "benchmark.toml"
BENCHMARK = HARNESS_ROOT.parent / "issue-pilot-benchmark"
BENCHMARK_SHA = "f7dbd4000d94dc5aab3835698dc3cb3bbd3eabc7"

REPRO_SOURCE = '''from fastapi.testclient import TestClient
from app.main import app

def test_sum_contract():
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/calc/sum", params={"start": 1, "end": 5})
        assert response.status_code == 200
        assert response.json()["result"] == 15, "sum_1_to_5"
'''

TARGET = "tests/_resolver/test_repro.py::test_sum_contract"
AVG = "tests/test_calculator.py::test_average_basic"
SUM_WEAK = "tests/test_calculator.py::test_sum_range_is_not_exclusive_end"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _mini_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "src"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "app").mkdir()
    (repo / "tests").mkdir()
    (repo / "app" / "calc.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "app" / "config.toml").write_text("x = 1\n", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (repo / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    return repo


def _phase(outcome: str, **kwargs) -> PhaseRecord:
    return PhaseRecord(outcome=outcome, **kwargs)


def _node(nodeid: str, status: str, message: str = "sum_1_to_5") -> NodeReport:
    if status == "PASS":
        return NodeReport(nodeid, _phase("passed"), _phase("passed"), _phase("passed"))
    if status == "SKIP":
        return NodeReport(nodeid, _phase("passed"), _phase("skipped"), _phase("passed"))
    return NodeReport(
        nodeid,
        _phase("passed"),
        _phase("failed", type="AssertionError", message=message, line=8, file="test_repro.py"),
        _phase("passed"),
    )


def _check(reports: list[NodeReport], *, kind: str, lint=(), lint_configured=True) -> CheckResult:
    nodes = {}
    failures = {}
    fingerprints = {}
    for report in reports:
        if report.call and report.call.outcome == "failed":
            status = "FAIL"
        elif report.call and report.call.outcome == "skipped":
            status = "SKIP"
        else:
            status = "PASS"
        nodes[report.nodeid] = status
        if status != "PASS" and report.call is not None:
            fp = f"call|{report.call.type}|{report.call.file}|{report.call.message}"
            failures[report.nodeid] = fp
            fingerprints[report.nodeid] = fp
    return CheckResult(
        nodes=nodes,
        failures=failures,
        lint=tuple(lint),
        complete=True,
        collected=tuple(item.nodeid for item in reports),
        reports=tuple(reports),
        exit_code=1 if failures else 0,
        kind=kind,
        fingerprints=fingerprints,
        lint_configured=lint_configured,
    )


def _spec() -> ReproSpec:
    return ReproSpec(
        source=REPRO_SOURCE,
        targets=(TARGET,),
        controls=(),
        evidence={TARGET: "/calc/sum start=1 end=5 expected 15"},
        markers={
            TARGET: FailureMarker(
                message="sum_1_to_5",
                line=8,
                file="test_repro.py",
            )
        },
    )


class TestPatchExport:
    def test_export_and_apply_roundtrip(self, tmp_path: Path) -> None:
        repo = _mini_repo(tmp_path)
        sha = resolve_base(repo, "HEAD")
        profile = load_profile(PROFILE_PATH)
        with open_workspace(repo, sha, profile, out=None) as work:
            (work.edit / "app" / "calc.py").write_text("VALUE = 2\n", encoding="utf-8")
            patch = work.export_checked_diff()
            assert patch.paths == ("app/calc.py",)
            assert b"VALUE = 2" in patch.data
            with work.apply_checked(patch) as clean:
                assert (clean / "app" / "calc.py").read_text(encoding="utf-8") == "VALUE = 2\n"
                assert not (clean / ".git").exists()

    @pytest.mark.parametrize(
        "mutator,match",
        [
            (lambda edit: None, "empty"),
            (lambda edit: (edit / "tests" / "test_calc.py").write_text("def test_ok():\n    assert False\n", encoding="utf-8"), "outside"),
            (
                lambda edit: (
                    (edit / "app" / "calc.py").write_text("VALUE = 2\n", encoding="utf-8"),
                    (edit / "app" / "config.toml").write_text("x = 2\n", encoding="utf-8"),
                ),
                "non-Python",
            ),
            (lambda edit: (edit / "ignored.py").write_text("x=1\n", encoding="utf-8"), "adds"),
        ],
    )
    def test_rejects_illegal_candidates(self, tmp_path: Path, mutator, match: str) -> None:
        repo = _mini_repo(tmp_path)
        sha = resolve_base(repo, "HEAD")
        profile = load_profile(PROFILE_PATH)
        with open_workspace(repo, sha, profile, out=None) as work:
            mutator(work.edit)
            with pytest.raises(WorkspaceError, match=match):
                work.export_checked_diff()

    def test_truncated_patch_does_not_apply(self, tmp_path: Path) -> None:
        repo = _mini_repo(tmp_path)
        sha = resolve_base(repo, "HEAD")
        profile = load_profile(PROFILE_PATH)
        with open_workspace(repo, sha, profile, out=None) as work:
            (work.edit / "app" / "calc.py").write_text("VALUE = 2\n" + ("# pad\n" * 2000), encoding="utf-8")
            patch = work.export_checked_diff()
            assert len(patch.data) > 10_000
            truncated = Patch(
                data=patch.data[:100],
                sha256=sha256_bytes(patch.data[:100]),
                paths=patch.paths,
                tree_sha256=patch.tree_sha256,
            )
            with pytest.raises(WorkspaceError):
                with work.apply_checked(truncated):
                    pass


class TestCandidateMatrix:
    def test_candidate_matrix(self) -> None:
        spec = _spec()
        baseline_repro = _check([_node(TARGET, "FAIL")], kind="repro")
        proof = validate_repro(spec, baseline_repro)
        baseline_reg = _check(
            [_node(SUM_WEAK, "FAIL", "weak"), _node(AVG, "PASS")],
            kind="regression",
        )
        lint_ok = CheckResult(nodes={}, failures={}, lint=(), complete=True, kind="lint")

        good = decide(
            compare_repro(proof, baseline_repro, _check([_node(TARGET, "PASS")], kind="repro")),
            compare_regression(
                baseline_reg,
                _check([_node(SUM_WEAK, "PASS"), _node(AVG, "PASS")], kind="regression"),
            ),
            compare_lint(lint_ok, lint_ok),
        )
        bad_sum = decide(
            compare_repro(
                proof,
                baseline_repro,
                _check([_node(TARGET, "FAIL", "sum_1_to_5\nassert 14 == 15")], kind="repro"),
            ),
            compare_regression(
                baseline_reg,
                _check([_node(SUM_WEAK, "PASS"), _node(AVG, "PASS")], kind="regression"),
            ),
            compare_lint(lint_ok, lint_ok),
        )
        broken_avg = decide(
            compare_repro(proof, baseline_repro, _check([_node(TARGET, "PASS")], kind="repro")),
            compare_regression(
                baseline_reg,
                _check([_node(SUM_WEAK, "PASS"), _node(AVG, "FAIL", "average")], kind="regression"),
            ),
            compare_lint(lint_ok, lint_ok),
        )
        assert good.outcome == "PASS"
        assert bad_sum.outcome == "FAIL" and bad_sum.reason == "REPRO_STILL_FAILS"
        assert broken_avg.outcome == "FAIL" and broken_avg.reason == "NEW_REGRESSION"
        delivered = {"good": good.outcome == "PASS", "bad": False, "avg": False}
        assert delivered["good"] is True
        assert delivered["bad"] is False
        assert broken_avg.status == "FAILED"


def _write_min_bundle(tmp_path: Path, *, verified: bool = True) -> Path:
    bundle = tmp_path / "run"
    profile_bytes = PROFILE_PATH.read_bytes()
    spec = _spec()
    baseline = _check([_node(TARGET, "FAIL")], kind="repro")
    proof = validate_repro(spec, baseline)
    patch = Patch(data=b"diff --git a/app/calc.py b/app/calc.py\n", sha256="", paths=("app/calc.py",), tree_sha256="abc")
    patch = Patch(
        data=patch.data,
        sha256=sha256_bytes(patch.data),
        paths=patch.paths,
        tree_sha256=patch.tree_sha256,
    )
    save_attempt(
        bundle,
        1,
        patch,
        {
            "checks": {
                "baseline": {
                    "repro": {
                        "nodes": dict(baseline.nodes),
                        "failures": dict(baseline.failures),
                        "lint": [],
                        "complete": True,
                        "fingerprints": dict(baseline.fingerprints),
                    }
                }
            }
        },
    )
    seal_bundle(
        bundle,
        manifest={
            "run_id": "test",
            "base_sha": "a" * 40,
            "view": "local",
            "view_sha256": "view",
            "image_id": "sha256:abc123",
            "status": "VERIFIED" if verified else "FAILED",
            "reason": "VERIFIED" if verified else "REPRO_STILL_FAILS",
            "last_attempt": 1,
            "changed_paths": ["app/calc.py"],
            "tree_sha256": "abc",
            "model": None,
            "model_calls": 0,
        },
        profile_bytes=profile_bytes,
        proof=proof,
        patch=patch if verified else None,
        verified=verified,
    )
    return bundle


class TestBundleAndCli:
    def test_bundle_integrity(self, tmp_path: Path) -> None:
        bundle = _write_min_bundle(tmp_path)
        load_verified_bundle(bundle)
        tampered = tmp_path / "tampered"
        tampered.mkdir()
        for path in bundle.rglob("*"):
            if path.is_file():
                target = tampered / path.relative_to(bundle)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(path.read_bytes())
        (tampered / "repro" / "test_repro.py").write_text("def test_sum_contract():\n    assert True\n", encoding="utf-8")
        with pytest.raises(Exception):
            load_verified_bundle(tampered)

        missing_image = tmp_path / "no-image"
        missing_image.mkdir()
        for path in bundle.rglob("*"):
            if path.is_file():
                target = missing_image / path.relative_to(bundle)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(path.read_bytes())
        manifest = json.loads((missing_image / "manifest.json").read_text(encoding="utf-8"))
        manifest["image_id"] = ""
        (missing_image / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with pytest.raises(Exception):
            load_verified_bundle(missing_image)

    def test_cli_exit_codes(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        import cli
        from resolver.contracts import Verification

        def boom(*_args, **_kwargs):
            raise AssertionError("create_client must not be called")

        monkeypatch.setattr("agent.client.create_client", boom)

        def fake_verify(outcome: str, status: str, code: int):
            def _inner(repo, bundle):
                return Verification(
                    outcome=outcome,  # type: ignore[arg-type]
                    reason=status,
                    delta={},
                    checks={"patch_sha256": "abc"},
                    status=status,
                    exit_code=code,
                )

            return _inner

        repo = tmp_path / "repo"
        repo.mkdir()
        bundle = tmp_path / "run"
        bundle.mkdir()
        monkeypatch.setattr("resolver.verify.verify", fake_verify("PASS", "REPLAY_PASS", 0))
        assert cli.main(["verify", "--repo", str(repo), "--run", str(bundle)]) == 0
        monkeypatch.setattr("resolver.verify.verify", fake_verify("FAIL", "REPLAY_FAIL", 1))
        assert cli.main(["verify", "--repo", str(repo), "--run", str(bundle)]) == 1
        monkeypatch.setattr("resolver.verify.verify", fake_verify("REVIEW", "NEEDS_HUMAN", 2))
        assert cli.main(["verify", "--repo", str(repo), "--run", str(bundle)]) == 2
        monkeypatch.setattr("resolver.verify.verify", fake_verify("ERROR", "INFRA_ERROR", 3))
        assert cli.main(["verify", "--repo", str(repo), "--run", str(bundle)]) == 3
        assert cli.main(["verify"]) == 3

    def test_failed_bundle_is_input_error(self, tmp_path: Path) -> None:
        bundle = _write_min_bundle(tmp_path, verified=False)
        with pytest.raises(Exception, match="VERIFIED"):
            load_verified_bundle(bundle)


def _benchmark_ready() -> bool:
    if not (BENCHMARK / ".git").exists():
        return False
    proc = subprocess.run(
        ["git", "-C", str(BENCHMARK), "cat-file", "-t", BENCHMARK_SHA],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


@pytest.mark.docker
class TestV4Docker:
    def test_v4_candidate_matrix(self, docker_preflight, tmp_path: Path) -> None:
        if not _benchmark_ready():
            pytest.skip("benchmark v4 checkout is missing")
        pytest.importorskip("resolver.checks")
        from resolver.checks import CheckCollector, resolve_image_id
        from resolver.verify import verify_candidate

        profile = load_profile(PROFILE_PATH)
        image_id = resolve_image_id(profile)
        spec = _spec()
        before_repo = _repo_fingerprint(BENCHMARK)

        classifications = []
        patches = {
            "good": ("return sum(range(start, end))", "return sum(range(start, end + 1))"),
            "off_by_one": (
                "return sum(range(start, end))",
                "return sum(range(start, end + 1)) - 1",
            ),
            "break_avg": (
                "return sum(range(start, end))",
                "return sum(range(start, end + 1))",
            ),
        }
        for name, (old, new) in patches.items():
            with open_workspace(BENCHMARK, BENCHMARK_SHA, profile, out=tmp_path / f"out-{name}") as work:
                collector = CheckCollector(profile, image_id=image_id, work_root=work.temp_root)
                baseline_reg = collector.run_regression(work.check_copy_from_base())
                baseline_lint = collector.run_lint(work.check_copy_from_base())
                baseline_repro = collector.run_repro(work.check_copy_from_base(), spec)
                proof = validate_repro(spec, baseline_repro)
                source = (work.edit / "app" / "calculator.py").read_text(encoding="utf-8")
                assert source.count(old) == 1
                (work.edit / "app" / "calculator.py").write_text(source.replace(old, new), encoding="utf-8")
                if name == "break_avg":
                    avg = (work.edit / "app" / "calculator.py").read_text(encoding="utf-8")
                    needle = "return sum(nums) / len(nums)"
                    assert needle in avg
                    (work.edit / "app" / "calculator.py").write_text(
                        avg.replace(needle, "return 0.0"),
                        encoding="utf-8",
                    )
                patch = work.export_checked_diff()
                from resolver.contracts import CollectedChecks

                baseline = CollectedChecks(
                    repro=baseline_repro, regression=baseline_reg, lint=baseline_lint
                )
                result = verify_candidate(work, baseline, proof, patch, collector)
                classifications.append((name, result.outcome, result.reason, patch.data))
        assert _repo_fingerprint(BENCHMARK) == before_repo
        by_name = {item[0]: item for item in classifications}
        assert by_name["good"][1] == "PASS"
        assert by_name["off_by_one"][1] == "FAIL"
        assert by_name["off_by_one"][2] == "REPRO_STILL_FAILS"
        assert by_name["break_avg"][1] == "FAIL"
        assert by_name["break_avg"][2] == "NEW_REGRESSION"
        assert b"end + 1" in by_name["good"][3]

    def test_v4_replay_without_key(self, docker_preflight, tmp_path: Path) -> None:
        if not _benchmark_ready():
            pytest.skip("benchmark v4 checkout is missing")
        from resolver.checks import CheckCollector, resolve_image_id
        from resolver.verify import verify_candidate
        from resolver.contracts import CollectedChecks

        profile = load_profile(PROFILE_PATH)
        image_id = resolve_image_id(profile)
        spec = _spec()
        bundle = tmp_path / "success-run"
        with open_workspace(BENCHMARK, BENCHMARK_SHA, profile, out=bundle) as work:
            collector = CheckCollector(profile, image_id=image_id, work_root=work.temp_root)
            baseline_reg = collector.run_regression(work.check_copy_from_base())
            baseline_lint = collector.run_lint(work.check_copy_from_base())
            baseline_repro = collector.run_repro(work.check_copy_from_base(), spec)
            proof = validate_repro(spec, baseline_repro)
            source = (work.edit / "app" / "calculator.py").read_text(encoding="utf-8")
            old = "return sum(range(start, end))"
            assert source.count(old) == 1
            (work.edit / "app" / "calculator.py").write_text(
                source.replace(old, "return sum(range(start, end + 1))"),
                encoding="utf-8",
            )
            patch = work.export_checked_diff()
            save_attempt(bundle, 1, patch, {"note": "candidate"})
            baseline = CollectedChecks(
                repro=baseline_repro, regression=baseline_reg, lint=baseline_lint
            )
            result = verify_candidate(work, baseline, proof, patch, collector)
            assert result.outcome == "PASS", result.reason
            save_attempt(bundle, 1, patch, {"checks": result.checks, "reason": result.reason})
            seal_bundle(
                bundle,
                manifest={
                    "run_id": "v4-002",
                    "harness_sha": "local",
                    "base_sha": BENCHMARK_SHA,
                    "view": "local",
                    "filter_rules_version": work.filter_rules_version,
                    "view_sha256": work.view_sha256,
                    "image_id": image_id,
                    "status": "VERIFIED",
                    "reason": result.reason,
                    "last_attempt": 1,
                    "changed_paths": list(patch.paths),
                    "tree_sha256": patch.tree_sha256,
                    "model": None,
                    "model_calls": 0,
                },
                profile_bytes=profile.raw_bytes,
                proof=proof,
                patch=patch,
                verified=True,
            )
        digest_before = _bundle_digest(bundle)
        env = os.environ.copy()
        env.pop("DEEPSEEK_API_KEY", None)
        env["ISSUE_PILOT_DISABLE_DOTENV"] = "1"
        codes = []
        outputs = []
        for _ in range(2):
            proc = subprocess.run(
                [
                    sys.executable,
                    str(HARNESS_ROOT / "cli.py"),
                    "verify",
                    "--repo",
                    str(BENCHMARK),
                    "--run",
                    str(bundle),
                ],
                cwd=HARNESS_ROOT,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            codes.append(proc.returncode)
            outputs.append(proc.stdout + proc.stderr)
        assert codes == [0, 0], outputs
        assert _bundle_digest(bundle) == digest_before
        replay_dirs = list(bundle.parent.glob(f"{bundle.name}.replay-*"))
        assert len(replay_dirs) == 2


def _repo_fingerprint(repo: Path) -> tuple[str, bytes, bytes]:
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"])
    index = subprocess.check_output(["git", "-C", str(repo), "ls-files", "--stage", "-z"])
    status = subprocess.check_output(
        ["git", "-C", str(repo), "status", "--porcelain=v1", "-z", "--untracked-files=all"]
    )
    return head.decode("ascii"), index, status


def _bundle_digest(bundle: Path) -> str:
    rows = []
    for path in sorted(bundle.rglob("*")):
        if path.is_file():
            rows.append(path.relative_to(bundle).as_posix() + ":" + sha256_bytes(path.read_bytes()))
    return sha256_bytes("\n".join(rows).encode("utf-8"))
