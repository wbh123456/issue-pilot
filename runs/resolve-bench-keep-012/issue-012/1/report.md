# Resolver report

Status: VERIFIED
Reason: VERIFIED

## Issue
After I cancelled a purchase, the activity log still listed it as an open sale.

## Evidence
source_sha256: 8ef648be421e7f35ae27a60b1eca3868b0b0ad10ea5a5c9350f1c2a280ba01a7
target tests/_resolver/test_repro.py::test_refunded_purchase_is_not_an_open_sale: app/audit.py open_sales() lists the latest activity event per order when it is a sale; app/orders.py refund_order() currently calls audit.record_sale instead of record_cancellation, so a cancelled/refunded purchase stays in the open-sale activity log.

## Patch
Changed paths: app/orders.py
Patch sha256: 6f360c17a75d6c50175a7498a2eacb5aca9cb4cab83b74e4dd616799b64e92a0

## Verification
PASS / VERIFIED

## Tool rejections
- REPRODUCE run_tests {"selector": "tests/test_sales_summary.py"}: unknown test selector: tests/test_sales_summary.py

## Replay
Run `python cli.py verify --repo <repo> --run <this directory>` without a model key.

## Limits
This run used the autonomous public view. It is not an independent RESOLVED score.
