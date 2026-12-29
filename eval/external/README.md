# External sample set

Two pytest instances sampled from `princeton-nlp/SWE-bench_Lite` `test`.
They are a local cross-repo calibration set. They are not a SWE-bench Lite score.

`python cli.py solve` still loads only `eval/dataset.json`. These tasks are
not wired into that runner.

## Layout

| Path | Visible to the agent | Contents |
| --- | --- | --- |
| `dataset.json` | Yes, after a future runner loads it | Issue text, repo, `base_commit`, image, visible test command |
| `issues/` | Yes | `problem_statement` only |
| `hidden/` | No | `test.patch`, `gold.patch`, `FAIL_TO_PASS`, `PASS_TO_PASS` |
| `calibration/` | No | Fail-before / pass-after evidence |

## Admission rule

A task is written here only after this sequence succeeds in the official
SWE-bench image, with network disabled:

1. Image parent commit is the dataset `base_commit`, and the SWE-bench setup
   commit changes file modes only (`0` insertions, `0` deletions).
2. Before `test.patch`, the `FAIL_TO_PASS` node is not collected.
3. After `test.patch` and before the gold patch, `FAIL_TO_PASS` fails and
   `PASS_TO_PASS` passes.
4. After the gold patch, both `FAIL_TO_PASS` and `PASS_TO_PASS` pass.

See `calibration/*/RECORD.md`.
