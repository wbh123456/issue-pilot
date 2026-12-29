# Calibration: ext-flask-4992

- Source: `princeton-nlp/SWE-bench_Lite` `test` / `pallets__flask-4992`
- Repo: `pallets/flask` @ `4c288bc97ea371817199908d0d9b12de9dae327e`
- Image: `swebench/sweb.eval.x86_64.pallets_1776_flask-4992:latest`
- Image digest: `sha256:bb1460876a7bc667f71b46aac744dd6f6d7f5f66e79902461cf76c6f8c4f7150`
- Image HEAD: `eb77706326fb6beef055de763b7f662085165508` (SWE-bench setup commit)
- Parent of image HEAD: dataset `base_commit`
- Content diff `base_commit..HEAD`: 0 insertions, 0 deletions
- Python in image: 3.11.10
- Network: none

## Hidden checks

- `FAIL_TO_PASS`: `tests/test_config.py::test_config_from_file_toml`
- `PASS_TO_PASS`: 18 nodes in `tests/test_config.py`

## Results

| Step | Command outcome |
| --- | --- |
| Collect `FAIL_TO_PASS` before `test.patch` | not collected, pytest exit 4 |
| `FAIL_TO_PASS` after `test.patch`, before gold patch | failed, exit 1. `Config.from_file()` rejected `text=False` |
| `PASS_TO_PASS` after `test.patch`, before gold patch | 18 passed, exit 0 |
| `FAIL_TO_PASS` after gold patch | 1 passed, exit 0 |
| `PASS_TO_PASS` after gold patch | 18 passed, exit 0 |

Admission: passed. The task is in `eval/external/dataset.json`.

Raw log: `run.log`. Machine-readable result: `result.json`.
