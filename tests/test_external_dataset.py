"""External sample-set admission, leak, and calibration checks."""

from __future__ import annotations

import json
from pathlib import Path

from eval.runner import HARNESS_ROOT, load_dataset

EXTERNAL_ROOT = HARNESS_ROOT / "eval" / "external"
PUBLIC_DATASET = EXTERNAL_ROOT / "dataset.json"
HIDDEN_KEYS = {
    "patch",
    "test_patch",
    "hints_text",
    "FAIL_TO_PASS",
    "PASS_TO_PASS",
    "gold_patch",
    "fail_to_pass",
    "pass_to_pass",
}


def _load_external() -> list[dict]:
    data = json.loads(PUBLIC_DATASET.read_text(encoding="utf-8"))
    assert isinstance(data, list)
    return data


class TestExternalDataset:
    def test_internal_dataset_ids_are_unchanged(self) -> None:
        ids = [task["id"] for task in load_dataset()]
        assert ids == [f"issue-{i:03d}" for i in range(1, 18)]

    def test_only_calibrated_tasks_are_admitted(self) -> None:
        tasks = _load_external()
        assert [task["id"] for task in tasks] == ["ext-flask-4992", "ext-pylint-5859"]
        for task in tasks:
            leaked = sorted(HIDDEN_KEYS & set(task))
            assert leaked == [], f"{task['id']} public record leaks {leaked}"
            issue_path = EXTERNAL_ROOT / task["issue_file"]
            assert issue_path.is_file()
            assert issue_path.read_text(encoding="utf-8") == task["issue"]
            assert "hints_text" not in task["issue"]

            hidden = EXTERNAL_ROOT / "hidden" / task["id"]
            score = json.loads((hidden / "score.json").read_text(encoding="utf-8"))
            assert (hidden / "test.patch").is_file()
            assert (hidden / "gold.patch").is_file()
            assert score["fail_to_pass"]
            assert score["instance_id"] == task["instance_id"]

            result = json.loads(
                (EXTERNAL_ROOT / "calibration" / task["id"] / "result.json").read_text(
                    encoding="utf-8"
                )
            )
            assert result["calibrated"] is True
            assert result["ftp_before_gold"] != "0"
            assert result["ftp_after_gold"] == "0"
            assert result["ptp_before_gold"] == "0"
            assert result["ptp_after_gold"] == "0"
            record = EXTERNAL_ROOT / "calibration" / task["id"] / "RECORD.md"
            assert record.is_file()
