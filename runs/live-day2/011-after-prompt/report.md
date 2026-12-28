# Resolver report

Status: NEEDS_HUMAN
Reason: BUDGET_EXHAUSTED

## Issue
The promotional code knocked the price down twice, and after I cancelled the purchase the item was still gone from the warehouse.


## Evidence
source_sha256: fecf378950a6abbff9d94d8d8bd6aafdfc0426d96e5ca19b4745e1064ecb61e6
target tests/_resolver/test_repro.py::test_promo_code_reduces_the_price_only_once: Issue: 'The promotional code knocked the price down twice'. Public evidence: tests/test_orders_coupon_refund.py::test_save10_on_a_ten_dollar_item_is_nine expects total 9.0 for a $10 widget with SAVE10 (baseline returns 8.1); app/orders.py::create_order calls pricing.apply_coupon(total, coupon) twice in a row.
target tests/_resolver/test_repro.py::test_cancelled_purchase_puts_the_item_back_in_the_warehouse: Issue: 'after I cancelled the purchase the item was still gone from the warehouse'. Public evidence: tests/test_activity_after_cancel.py cancels an order via POST /orders/{id}/refund; app/orders.py::refund_order never calls inventory.release (grep for 'release' shows it is defined in app/inventory.py:30 and never called), so GET /inventory/{sku} stays depleted after the refund.

## Patch
No candidate patch.

## Verification
No candidate verification.

## Replay
Run `python cli.py verify --repo <repo> --run <this directory>` without a model key.

## Limits
This run used the public local view. It is not an independent RESOLVED score.
