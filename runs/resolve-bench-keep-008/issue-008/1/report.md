# Resolver report

Status: VERIFIED
Reason: VERIFIED

## Issue
I submitted the same checkout twice and got two receipts.

## Evidence
source_sha256: e7710f2230a974d23e84c385616d243ea422a019e91f003d6e377292a773dd1a
target tests/_resolver/test_repro.py::test_duplicate_idempotency_key_sends_only_one_receipt: POST /orders accepts an Idempotency-Key header (app/main.py:77 -> orders.create_order idempotency_key) that is stored on the order but never used to deduplicate: retrying the same checkout produces a second order and a second receipt dispatched via orders._after_create -> notifications.dispatch_receipt, so the inbox holds two 'receipt' messages for the same checkout.

## Patch
Changed paths: app/orders.py
Patch sha256: 5c0abf6a80cee11418131c6940cb09b33dca6e0caeb5710f06099cb3296340f1

## Verification
PASS / VERIFIED

## Replay
Run `python cli.py verify --repo <repo> --run <this directory>` without a model key.

## Limits
This run used the autonomous public view. It is not an independent RESOLVED score.
