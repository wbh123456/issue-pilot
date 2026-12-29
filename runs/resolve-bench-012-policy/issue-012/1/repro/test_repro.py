"""Reproduction: a cancelled purchase is still logged as an open sale."""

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


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _create_order(token: str) -> int:
    created = client.post(
        "/orders",
        json={"items": [{"sku": "widget", "price": 10.0, "qty": 1}]},
        headers=_auth(token),
    )
    assert created.status_code == 200, created.text
    return int(created.json()["id"])


def _cancel(token: str, order_id: int) -> None:
    cancelled = client.post(f"/orders/{order_id}/refund", headers=_auth(token))
    assert cancelled.status_code == 200, cancelled.text


def test_cancelled_purchase_is_not_listed_as_an_open_sale():
    from app import audit

    token = _login_alice()
    order_id = _create_order(token)
    _cancel(token, order_id)

    open_ids = [row["order_id"] for row in audit.open_sales()]
    assert order_id not in open_ids, "cancelled_purchase_still_listed_as_an_open_sale"


def test_activity_log_for_cancelled_purchase_ends_in_a_cancellation():
    token = _login_alice()
    order_id = _create_order(token)
    _cancel(token, order_id)

    log = client.get(
        "/audit/events",
        params={"order_id": order_id},
        headers=_auth(token),
    )
    assert log.status_code == 200, log.text
    kinds = [event["kind"] for event in log.json()["events"]]
    assert kinds and kinds[-1] == "cancellation", "activity_log_last_event_is_still_a_sale"


def test_open_sale_is_logged_before_any_cancellation():
    from app import audit

    token = _login_alice()
    order_id = _create_order(token)

    log = client.get(
        "/audit/events",
        params={"order_id": order_id},
        headers=_auth(token),
    )
    assert log.status_code == 200, log.text
    kinds = [event["kind"] for event in log.json()["events"]]
    assert kinds == ["sale"]
    assert order_id in [row["order_id"] for row in audit.open_sales()]
