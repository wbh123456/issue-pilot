# Resolver report

Status: VERIFIED
Reason: VERIFIED

## Issue
/calc/sum?start=1&end=5 returns 10, expected 15


## Evidence
source_sha256: deb17641cff94eb92c3d80d28d5c948e98d1ea229eeb029308fa2dacecf5bbdb
target tests/_resolver/test_repro.py::test_sum_inclusive_start_1_end_5_is_15: Issue: /calc/sum?start=1&end=5 returns 10, expected 15; app/calculator.py documents sum_inclusive as inclusive but uses range(start, end).
target tests/_resolver/test_repro.py::test_calc_sum_endpoint_start_1_end_5_is_15: Issue: /calc/sum?start=1&end=5 returns 10, expected 15; tests/test_calculator.py asserts the endpoint result is not the exclusive sum 10.

## Patch
Changed paths: app/calculator.py
Patch sha256: b82d5e774bc85bfcfdb44b7bf567795e182930771113c1e7e9bc30714061d94d

## Verification
PASS / VERIFIED

## Replay
Run `python cli.py verify --repo <repo> --run <this directory>` without a model key.

## Limits
This run used the public local view. It is not an independent RESOLVED score.
