# Resolver report

Status: VERIFIED
Reason: VERIFIED

## Issue
After I cancelled a purchase, the activity log still listed it as an open sale.

## Evidence
source_sha256: 6f4c51414f092b1fb0bf5a8124cda2ed680d66ba180d347f6d9036c9f6ac2681
target tests/_resolver/test_repro.py::test_cancelled_purchase_is_not_listed_as_an_open_sale: app/audit.py defines KIND_SALE/KIND_CANCEL with record_sale()/record_cancellation() and open_sales() reports every order whose latest activity event is a sale; app/main.py exposes POST /orders/{order_id}/refund as the cancellation path, so a cancelled purchase must not remain in open_sales().
target tests/_resolver/test_repro.py::test_activity_log_for_cancelled_purchase_ends_in_a_cancellation: app/audit.py append-only activity stream with KIND_CANCEL='cancellation' and record_cancellation(); app/main.py GET /audit/events returns audit.events_for_order(order_id) in append order, so the last logged event for a cancelled purchase is expected to be the cancellation rather than another sale.

## Patch
Changed paths: app/orders.py
Patch sha256: 6f360c17a75d6c50175a7498a2eacb5aca9cb4cab83b74e4dd616799b64e92a0

## Verification
PASS / VERIFIED

## Replay
Run `python cli.py verify --repo <repo> --run <this directory>` without a model key.

## Limits
This run used the autonomous public view. It is not an independent RESOLVED score.
