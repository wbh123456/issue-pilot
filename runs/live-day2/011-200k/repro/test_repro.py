"""Independent reproduction for double coupon discount and missing restock on cancellation."""

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app, raise_server_exceptions=False)


def _login_alice() -> str:
    response = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "alicepass1"},
    )
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def test_coupon_save10_is_applied_only_once():
    token = _login_alice()
    response = client.post(
        "/orders",
        json={
            "items": [{"sku": "widget", "price": 10.0, "qty": 1}],
            "coupon": "SAVE10",
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 9.0, "coupon_save10_single_discount"


def test_cancelled_order_restocks_warehouse():
    token = _login_alice()
    headers = {"Authorization": f"Bearer {token}"}

    before = client.get("/inventory/gadget").json()["stock"]
    created = client.post(
        "/orders",
        json={"items": [{"sku": "gadget", "price": 5.0, "qty": 1}]},
        headers=headers,
    )
    assert created.status_code == 200, created.text
    order_id = created.json()["id"]
    assert client.get("/inventory/gadget").json()["stock"] == before - 1

    refunded = client.post(f"/orders/{order_id}/refund", headers=headers)
    assert refunded.status_code == 200, refunded.text
    after = client.get("/inventory/gadget").json()["stock"]
    assert after == before, "cancelled_order_restocks_warehouse"
