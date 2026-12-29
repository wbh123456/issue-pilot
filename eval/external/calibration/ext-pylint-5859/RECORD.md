# Calibration: ext-pylint-5859

- Source: `princeton-nlp/SWE-bench_Lite` `test` / `pylint-dev__pylint-5859`
- Repo: `pylint-dev/pylint` @ `182cc539b8154c0710fcea7e522267e42eba8899`
- Image: `swebench/sweb.eval.x86_64.pylint-dev_1776_pylint-5859:latest`
- Image digest: `sha256:12412d9d1d7a06b8fa30dd0ff14ae67177fffee77d1e6ac277606fb7334837cf`
- Image HEAD: `e60d064d597e181942a954573dc7556616eab7a5` (SWE-bench setup commit)
- Parent of image HEAD: dataset `base_commit`
- Content diff `base_commit..HEAD`: 0 insertions, 0 deletions
- Python in image: 3.9.20
- Network: none

## Hidden checks

- `FAIL_TO_PASS`: `tests/checkers/unittest_misc.py::TestFixme::test_non_alphanumeric_codetag`
- `PASS_TO_PASS`: 10 nodes in `tests/checkers/unittest_misc.py::TestFixme`

## Results

| Step | Command outcome |
| --- | --- |
| Collect `FAIL_TO_PASS` before `test.patch` | not collected, pytest exit 4 |
| `FAIL_TO_PASS` after `test.patch`, before gold patch | failed, exit 1. `--notes=???` produced no `fixme` message |
| `PASS_TO_PASS` after `test.patch`, before gold patch | 10 passed, exit 0 |
| `FAIL_TO_PASS` after gold patch | 1 passed, exit 0 |
| `PASS_TO_PASS` after gold patch | 10 passed, exit 0 |

Admission: passed. The task is in `eval/external/dataset.json`.

Raw log: `run.log`. Machine-readable result: `result.json`.
