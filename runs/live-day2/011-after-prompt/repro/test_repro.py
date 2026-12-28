"""Independent repro: promo code applied twice, stock kept after cancel.

Public evidence:
  * tests/test_orders_coupon_refund.py expects SAVE10 on a $10 item to be 9.0
    (app/orders.py::create_order calls pricing.apply_coupon twice).
  * "after I cancelled the purchase the item was still gone from the
    warehouse" - app/orders.py::refund_order never calls inventory.release.
"""

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app, raise_server_exceptions=False)


def _login_alice() -> str:
    r = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "alicepass1"},
    )
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def test_promo_code_reduces_the_price_only_once():
    token = _login_alice()
    r = client.post(
        "/orders",
        json={
            "items": [{"sku": "widget", "price": 10.0, "qty": 1}],
            "coupon": "SAVE10",
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    total = r.json()["total"]
    assert total == 9.0, f"promo_discount_applied_twice: expected 9.0, got {total}"


def test_cancelled_purchase_puts_the_item_back_in_the_warehouse():
    token = _login_alice()
    headers = {"Authorization": f"Bearer {token}"}
    before = client.get("/inventory/gadget").json()["stock"]

    created = client.post(
        "/orders",
        json={"items": [{"sku": "gadget", "price": 5.0, "qty": 2}]},
        headers=headers,
    )
    assert created.status_code == 200, created.text
    order_id = created.json()["id"]
    assert client.get("/inventory/gadget").json()["stock"] == before - 2

    cancelled = client.post(f"/orders/{order_id}/refund", headers=headers)
    assert cancelled.status_code == 200, cancelled.text

    after = client.get("/inventory/gadget").json()["stock"]
    assert after == before, (
        f"stock_not_restored_after_cancel: expected {before}, got {after}"
    )


def test_order_without_coupon_keeps_the_listed_price():
    """Control: no promo code means no discount at all."""
    token = _login_alice()
    r = client.post(
        "/orders",
        json={"items": [{"sku": "widget", "price": 10.0, "qty": 1}]},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["total"] == 10.0, r.text
