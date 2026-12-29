"""Reproduction: retrying the same checkout with the same Idempotency-Key
must not send a second receipt (or create a second order)."""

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


def _submit(headers: dict, key: str):
    return client.post(
        "/orders",
        json={"items": [{"sku": "gadget", "price": 5.0, "qty": 1}]},
        headers={**headers, "Idempotency-Key": key},
    )


def _receipts(headers: dict) -> list[dict]:
    r = client.get("/notifications/inbox", headers=headers)
    assert r.status_code == 200, r.text
    return [m for m in r.json()["messages"] if m["template"] == "receipt"]


def test_duplicate_idempotency_key_sends_only_one_receipt():
    token = _login_alice()
    headers = {"Authorization": f"Bearer {token}"}

    first = _submit(headers, "checkout-abc")
    assert first.status_code == 200, first.text

    # Retry of the very same checkout with the same Idempotency-Key.
    second = _submit(headers, "checkout-abc")
    assert second.status_code in (200, 400, 409, 422), second.text

    receipts = _receipts(headers)
    assert len(receipts) == 1, "duplicate_receipt_for_same_idempotency_key"


def test_distinct_idempotency_keys_still_send_two_receipts():
    token = _login_alice()
    headers = {"Authorization": f"Bearer {token}"}

    assert _submit(headers, "checkout-1").status_code == 200
    assert _submit(headers, "checkout-2").status_code == 200

    receipts = _receipts(headers)
    assert len(receipts) == 2, "distinct_checkouts_keep_separate_receipts"
