# Resolver report

Status: VERIFIED
Reason: VERIFIED

## Issue
The promotional code knocked the price down twice, and after I cancelled the purchase the item was still gone from the warehouse.


## Evidence
source_sha256: 20000ae6eddbca67c74d90622301f28621e8e5c54b2bfd180a71ad68a9d1d30f
target tests/_resolver/test_repro.py::test_coupon_save10_is_applied_only_once: Public test tests/test_orders_coupon_refund.py: test_save10_on_a_ten_dollar_item_is_nine expects a $10 item with coupon SAVE10 to total 9.0; app/orders.py create_order calls pricing.apply_coupon twice.
target tests/_resolver/test_repro.py::test_cancelled_order_restocks_warehouse: Issue symptom: after cancelling a purchase the item is still gone from the warehouse. app/main.py exposes GET /inventory/{sku} and POST /orders/{order_id}/refund; app/inventory.py provides release() to restore stock, and app/orders.py refund_order never calls it.

## Patch
Changed paths: app/orders.py
Patch sha256: 4e01d9e85d16d47005bb36706c142872d0d482d0a5ad873c7b02874203d31fc7

## Verification
PASS / VERIFIED

## Replay
Run `python cli.py verify --repo <repo> --run <this directory>` without a model key.

## Limits
This run used the public local view. It is not an independent RESOLVED score.
