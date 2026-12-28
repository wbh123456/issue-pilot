"""Reproduction: a replayed checkout must not charge or receipt twice.

The public checkout endpoint accepts an ``Idempotency-Key`` header
(app/main.py) and forwards it to ``orders.create_order`` (app/orders.py),
which stores the key on the order record but never consults it. Submitting
the same checkout twice therefore allocates stock twice, charges twice,
creates two orders, and dispatches two receipt messages to the inbox.
"""

from fastapi.testclient import TestClient

from app import notifications, orders
from app.main import app

client = TestClient(app, raise_server_exceptions=False)

ITEMS = [{"sku": "gadget", "price": 5.0, "qty": 1}]


def _login_alice() -> str:
    r = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "alicepass1"},
    )
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def _submit(headers: dict, key: str | None):
    send = dict(headers)
    if key is not None:
        send["Idempotency-Key"] = key
    return client.post("/orders", json={"items": ITEMS}, headers=send)


def _receipts() -> list[dict]:
    return [m for m in notifications.list_messages() if m.get("template") == "receipt"]


def test_replayed_checkout_sends_only_one_receipt():
    token = _login_alice()
    headers = {"Authorization": f"Bearer {token}"}

    first = _submit(headers, "checkout-key-1")
    assert first.status_code == 200, first.text

    second = _submit(headers, "checkout-key-1")
    assert second.status_code < 500, second.text

    receipts = _receipts()
    assert len(receipts) == 1, "replayed_checkout_sent_an_extra_receipt"


def test_replayed_checkout_creates_only_one_order():
    token = _login_alice()
    headers = {"Authorization": f"Bearer {token}"}

    first = _submit(headers, "checkout-key-2")
    assert first.status_code == 200, first.text

    second = _submit(headers, "checkout-key-2")
    assert second.status_code < 500, second.text

    assert len(orders.list_orders()) == 1, "replayed_checkout_created_a_second_order"


def test_replayed_checkout_returns_the_original_order():
    token = _login_alice()
    headers = {"Authorization": f"Bearer {token}"}

    first = _submit(headers, "checkout-key-3")
    assert first.status_code == 200, first.text
    original_id = first.json()["id"]

    second = _submit(headers, "checkout-key-3")
    if second.status_code == 200:
        assert second.json()["id"] == original_id, "replayed_checkout_returned_a_different_order_id"


def test_distinct_idempotency_keys_still_create_two_orders():
    token = _login_alice()
    headers = {"Authorization": f"Bearer {token}"}

    first = _submit(headers, "key-a")
    second = _submit(headers, "key-b")
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text

    assert len(orders.list_orders()) == 2
    assert len(_receipts()) == 2


def test_checkouts_without_a_key_are_not_merged():
    token = _login_alice()
    headers = {"Authorization": f"Bearer {token}"}

    first = _submit(headers, None)
    second = _submit(headers, None)
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text

    assert len(orders.list_orders()) == 2
