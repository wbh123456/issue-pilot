"""Replay fail-before / pass-after calibration inside official SWE-bench images."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent

CASES = [
    {
        "id": "pallets__flask-4992",
        "image": "swebench/sweb.eval.x86_64.pallets_1776_flask-4992:latest",
        "base": "4c288bc97ea371817199908d0d9b12de9dae327e",
        "ftp": "tests/test_config.py::test_config_from_file_toml",
        "ptp": [
            "tests/test_config.py::test_config_from_pyfile",
            "tests/test_config.py::test_config_from_object",
            "tests/test_config.py::test_config_from_file_json",
            "tests/test_config.py::test_from_prefixed_env",
            "tests/test_config.py::test_from_prefixed_env_custom_prefix",
            "tests/test_config.py::test_from_prefixed_env_nested",
            "tests/test_config.py::test_config_from_mapping",
            "tests/test_config.py::test_config_from_class",
            "tests/test_config.py::test_config_from_envvar",
            "tests/test_config.py::test_config_from_envvar_missing",
            "tests/test_config.py::test_config_missing",
            "tests/test_config.py::test_config_missing_file",
            "tests/test_config.py::test_custom_config_class",
            "tests/test_config.py::test_session_lifetime",
            "tests/test_config.py::test_get_namespace",
            "tests/test_config.py::test_from_pyfile_weird_encoding[utf-8]",
            "tests/test_config.py::test_from_pyfile_weird_encoding[iso-8859-15]",
            "tests/test_config.py::test_from_pyfile_weird_encoding[latin-1]",
        ],
    },
    {
        "id": "pylint-dev__pylint-5859",
        "image": "swebench/sweb.eval.x86_64.pylint-dev_1776_pylint-5859:latest",
        "base": "182cc539b8154c0710fcea7e522267e42eba8899",
        "ftp": "tests/checkers/unittest_misc.py::TestFixme::test_non_alphanumeric_codetag",
        "ptp": [
            "tests/checkers/unittest_misc.py::TestFixme::test_fixme_with_message",
            "tests/checkers/unittest_misc.py::TestFixme::test_todo_without_message",
            "tests/checkers/unittest_misc.py::TestFixme::test_xxx_without_space",
            "tests/checkers/unittest_misc.py::TestFixme::test_xxx_middle",
            "tests/checkers/unittest_misc.py::TestFixme::test_without_space_fixme",
            "tests/checkers/unittest_misc.py::TestFixme::test_absent_codetag",
            "tests/checkers/unittest_misc.py::TestFixme::test_other_present_codetag",
            "tests/checkers/unittest_misc.py::TestFixme::test_issue_2321_should_not_trigger",
            "tests/checkers/unittest_misc.py::TestFixme::test_issue_2321_should_trigger",
            "tests/checkers/unittest_misc.py::TestFixme::test_dont_trigger_on_todoist",
        ],
    },
]


def docker_run(image: str, host_dir: Path, script: str) -> subprocess.CompletedProcess[str]:
    mount = str(host_dir.resolve()).replace("\\", "/")
    return subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "-v",
            f"{mount}:/calib:ro",
            image,
            "bash",
            "-lc",
            script,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def bash_script(case: dict) -> str:
    ptp = " ".join(json.dumps(node) for node in case["ptp"])
    ftp = json.dumps(case["ftp"])
    return f"""
set -euo pipefail
source /opt/miniconda3/bin/activate
conda activate testbed
cd /testbed
echo HEAD=$(git rev-parse HEAD)
echo PARENT=$(git rev-parse HEAD^)
echo CONTENT_DIFF=$(git diff --numstat {case["base"]} HEAD | awk '{{i+=$1; d+=$2}} END {{print i+0 "," d+0}}')
echo STATUS_BEGIN
git status --porcelain
echo STATUS_END
python -V
echo '=== collect FTP before test_patch ==='
set +e
python -m pytest --collect-only -q {ftp}
echo COLLECT_BEFORE_TEST_PATCH=$?
set -e
git apply /calib/test.patch
echo '=== FTP before gold ==='
set +e
python -m pytest -q {ftp}
echo FTP_BEFORE_GOLD=$?
echo '=== PTP before gold ==='
python -m pytest -q {ptp}
echo PTP_BEFORE_GOLD=$?
set -e
git apply /calib/gold.patch
echo '=== FTP after gold ==='
set +e
python -m pytest -q {ftp}
echo FTP_AFTER_GOLD=$?
echo '=== PTP after gold ==='
python -m pytest -q {ptp}
echo PTP_AFTER_GOLD=$?
"""


def parse_marker(output: str, name: str) -> str | None:
    prefix = name + "="
    for line in output.splitlines():
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return None


def main() -> int:
    summary = []
    failed = False
    for case in CASES:
        case_dir = ROOT / case["id"]
        proc = docker_run(case["image"], case_dir, bash_script(case))
        log = proc.stdout + "\n--- stderr ---\n" + proc.stderr
        (case_dir / "calibration.log").write_text(log, encoding="utf-8")
        head = parse_marker(proc.stdout, "HEAD")
        parent = parse_marker(proc.stdout, "PARENT")
        content_diff = parse_marker(proc.stdout, "CONTENT_DIFF")
        record = {
            "instance_id": case["id"],
            "image": case["image"],
            "expected_base_commit": case["base"],
            "observed_head": head,
            "observed_parent": parent,
            "content_diff_files": content_diff,
            "base_matches": parent == case["base"] and content_diff == "0,0",
            "docker_exit": proc.returncode,
            "collect_before_test_patch": parse_marker(proc.stdout, "COLLECT_BEFORE_TEST_PATCH"),
            "ftp_before_gold": parse_marker(proc.stdout, "FTP_BEFORE_GOLD"),
            "ptp_before_gold": parse_marker(proc.stdout, "PTP_BEFORE_GOLD"),
            "ftp_after_gold": parse_marker(proc.stdout, "FTP_AFTER_GOLD"),
            "ptp_after_gold": parse_marker(proc.stdout, "PTP_AFTER_GOLD"),
        }
        record["calibrated"] = (
            record["base_matches"]
            and record["ftp_before_gold"] not in {None, "0"}
            and record["ptp_before_gold"] == "0"
            and record["ftp_after_gold"] == "0"
            and record["ptp_after_gold"] == "0"
        )
        (case_dir / "calibration.json").write_text(
            json.dumps(record, indent=2) + "\n", encoding="utf-8"
        )
        summary.append(record)
        print(json.dumps(record, indent=2))
        if not record["calibrated"]:
            failed = True
            print(proc.stdout)
            print(proc.stderr)
    (ROOT / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
