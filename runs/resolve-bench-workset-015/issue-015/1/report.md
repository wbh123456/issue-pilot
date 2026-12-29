# Resolver report

Status: NEEDS_HUMAN
Reason: BUDGET_EXHAUSTED

## Issue
InclusiveTotal still matches the in-store figure on a teammate warehouse checkout with a coupon refund, staff pages, and campaign ticket.

## Evidence
No frozen reproduction.

## Patch
No candidate patch.

## Verification
No candidate verification.

## Tool rejections
- REPRODUCE run_tests {"selector": "tests/test_sales_summary.py"}: unknown test selector: tests/test_sales_summary.py
- REPRODUCE run_tests {"selector": "tests/test_orders_total.py"}: unknown test selector: tests/test_orders_total.py

## Replay
Run `python cli.py verify --repo <repo> --run <this directory>` without a model key.

## Limits
This run used the autonomous public view. It is not an independent RESOLVED score.
