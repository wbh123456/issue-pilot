"""Local observer plugin and report integrity checks."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from resolver.checks import parse_pytest_report, parse_ruff_report

HARNESS_ROOT = Path(__file__).resolve().parents[2]
OBSERVER_SRC = HARNESS_ROOT / "sandbox" / "observer.py"


def _run_observer(tmp_path: Path, test_source: str, check_id: str = "obs-1") -> tuple[int, dict, str]:
    project = tmp_path / "project"
    results = tmp_path / "results"
    plugin_dir = tmp_path / "plugin"
    project.mkdir()
    results.mkdir()
    plugin_dir.mkdir()
    shutil.copyfile(OBSERVER_SRC, plugin_dir / "issue_pilot_observer.py")
    (project / "test_sample.py").write_text(test_source, encoding="utf-8")
    env = os.environ.copy()
    env["PYTHONPATH"] = str(plugin_dir)
    env["RESOLVER_CHECK_ID"] = check_id
    env["RESOLVER_RESULTS_DIR"] = str(results)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "issue_pilot_observer",
            "-p",
            "no:cacheprovider",
            "test_sample.py",
            "-q",
        ],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    payload = json.loads((results / "pytest.json").read_text(encoding="utf-8"))
    return proc.returncode, payload, proc.stdout + proc.stderr


class TestObserver:
    def test_records_assertion_failure(self, tmp_path: Path) -> None:
        code, payload, _out = _run_observer(
            tmp_path,
            "def test_sum_contract():\n    assert 10 == 15, 'sum_1_to_5'\n",
        )
        assert code == 1
        parsed = parse_pytest_report(
            payload, check_id="obs-1", exit_code=code, kind="repro"
        )
        assert parsed.complete
        node = "test_sample.py::test_sum_contract"
        assert parsed.nodes[node] == "FAIL"
        report = parsed.reports[0]
        assert report.call is not None
        assert report.call.type == "AssertionError"
        assert "sum_1_to_5" in str(report.call.message)

    def test_truncated_json_is_rejected(self, tmp_path: Path) -> None:
        code, payload, _out = _run_observer(
            tmp_path,
            "def test_ok():\n    print('x' * 12000)\n    assert True\n",
        )
        assert code == 0
        parsed = parse_pytest_report(
            payload,
            check_id="obs-1",
            exit_code=code,
            kind="regression",
            stdout="x" * 12000,
        )
        assert parsed.complete
        broken = dict(payload)
        broken["finished"] = False
        rejected = parse_pytest_report(
            broken, check_id="obs-1", exit_code=code, kind="regression"
        )
        assert not rejected.complete

    def test_ruff_exit_contract(self, tmp_path: Path) -> None:
        project = tmp_path / "proj"
        project.mkdir()
        (project / "app.py").write_text("x = 1\n", encoding="utf-8")
        empty = parse_ruff_report(
            [], exit_code=0, project_root=project, check_id="r1"
        )
        assert empty.complete
        bad = parse_ruff_report(
            {"not": "array"}, exit_code=0, project_root=project, check_id="r1"
        )
        assert not bad.complete
