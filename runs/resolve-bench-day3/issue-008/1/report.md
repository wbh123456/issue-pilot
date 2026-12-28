# Resolver report

Status: VERIFIED
Reason: VERIFIED

## Issue
I submitted the same checkout twice and got two receipts.

## Evidence
source_sha256: b9a976469dcc153e228827986771ec02f94b063885e273d79f4cba6a405325be
target tests/_resolver/test_repro.py::test_replayed_checkout_sends_only_one_receipt: Issue report: 'I submitted the same checkout twice and got two receipts.' POST /orders (app/main.py::create_order_endpoint) accepts an Idempotency-Key header and forwards it to orders.create_order, but app/orders.py::create_order only records the key on the order and always calls _after_create -> notifications.dispatch_receipt, so a replayed checkout appends a second receipt message to the inbox.
target tests/_resolver/test_repro.py::test_replayed_checkout_creates_only_one_order: app/orders.py::create_order takes idempotency_key but never checks prior orders for that key before inventory.allocate_bin / payments.charge / _ORDERS.append, so replaying the same checkout with the same Idempotency-Key adds a second entry to the order store instead of replaying the first result.
target tests/_resolver/test_repro.py::test_replayed_checkout_returns_the_original_order: POST /orders returns the order dict from app/orders.py::create_order; replaying an Idempotency-Key must return the original order rather than a new order id, per the declared Idempotency-Key header contract in app/main.py.

## Patch
Changed paths: app/orders.py
Patch sha256: 0f847d4dc1684a9ee00ae8edbe40d57c1c5b42a9dc40e7c09564dafbd9da8281

## Verification
PASS / VERIFIED

## Replay
Run `python cli.py verify --repo <repo> --run <this directory>` without a model key.

## Limits
This run used the autonomous public view. It is not an independent RESOLVED score.
