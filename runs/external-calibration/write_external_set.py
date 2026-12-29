"""Write the calibrated external sample set from saved Lite instances."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

HARNESS = Path(__file__).resolve().parents[2]
SRC = Path(__file__).resolve().parent
DEST = HARNESS / "eval" / "external"

TASKS = [
    {
        "id": "ext-flask-4992",
        "instance_id": "pallets__flask-4992",
        "repo_url": "https://github.com/pallets/flask.git",
        "image": "swebench/sweb.eval.x86_64.pallets_1776_flask-4992:latest",
        "image_digest": "sha256:bb1460876a7bc667f71b46aac744dd6f6d7f5f66e79902461cf76c6f8c4f7150",
        "test_command": "pytest tests/test_config.py -q",
        "source_roots": ["src/flask"],
        "test_roots": ["tests"],
    },
    {
        "id": "ext-pylint-5859",
        "instance_id": "pylint-dev__pylint-5859",
        "repo_url": "https://github.com/pylint-dev/pylint.git",
        "image": "swebench/sweb.eval.x86_64.pylint-dev_1776_pylint-5859:latest",
        "image_digest": "sha256:12412d9d1d7a06b8fa30dd0ff14ae67177fffee77d1e6ac277606fb7334837cf",
        "test_command": "pytest tests/checkers/unittest_misc.py -q",
        "source_roots": ["pylint"],
        "test_roots": ["tests"],
    },
]


def load_instance(instance_id: str) -> dict:
    return json.loads((SRC / instance_id / "instance.json").read_text(encoding="utf-8"))


def parse_list(value):
    if isinstance(value, str):
        return json.loads(value)
    return list(value)


def main() -> None:
    public = []
    DEST.mkdir(parents=True, exist_ok=True)
    (DEST / "issues").mkdir(exist_ok=True)
    (DEST / "hidden").mkdir(exist_ok=True)
    (DEST / "calibration").mkdir(exist_ok=True)

    for spec in TASKS:
        row = load_instance(spec["instance_id"])
        issue = row["problem_statement"].replace("\r\n", "\n")
        public.append(
            {
                "id": spec["id"],
                "split": "external",
                "source": "princeton-nlp/SWE-bench_Lite",
                "source_split": "test",
                "instance_id": spec["instance_id"],
                "repo": row["repo"],
                "repo_url": spec["repo_url"],
                "base_commit": row["base_commit"],
                "version": row["version"],
                "issue": issue,
                "issue_file": f"issues/{spec['id']}.md",
                "image": spec["image"],
                "image_digest": spec["image_digest"],
                "test_command": spec["test_command"],
                "source_roots": spec["source_roots"],
                "test_roots": spec["test_roots"],
            }
        )
        (DEST / "issues" / f"{spec['id']}.md").write_text(issue, encoding="utf-8")

        hidden_dir = DEST / "hidden" / spec["id"]
        hidden_dir.mkdir(parents=True, exist_ok=True)
        (hidden_dir / "test.patch").write_bytes(
            row["test_patch"].replace("\r\n", "\n").encode("utf-8")
        )
        (hidden_dir / "gold.patch").write_bytes(
            row["patch"].replace("\r\n", "\n").encode("utf-8")
        )
        score = {
            "instance_id": spec["instance_id"],
            "fail_to_pass": parse_list(row["FAIL_TO_PASS"]),
            "pass_to_pass": parse_list(row["PASS_TO_PASS"]),
            "test_patch": "test.patch",
            "gold_patch": "gold.patch",
        }
        (hidden_dir / "score.json").write_text(
            json.dumps(score, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

        calib_dir = DEST / "calibration" / spec["id"]
        calib_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SRC / spec["instance_id"] / "calibration.json", calib_dir / "result.json")
        shutil.copy2(SRC / spec["instance_id"] / "calibration.log", calib_dir / "run.log")

    (DEST / "dataset.json").write_text(
        json.dumps(public, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print("wrote", DEST)


if __name__ == "__main__":
    main()
