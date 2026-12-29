"""GET /auth/me with an expired (old) token must be rejected, not 500."""

from fastapi.testclient import TestClient

from app import auth
from app.main import app

client = TestClient(app, raise_server_exceptions=False)


def _expired_token() -> str:
    # create_token with a negative lifetime produces a token whose exp is in the past.
    return auth.create_token(user_id=1, expires_in_seconds=-60)


def test_expired_token_on_auth_me_is_rejected_not_500():
    token = _expired_token()
    r = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code != 500, "expired_token_auth_me_not_500"
    assert r.status_code in (401, 403), "expired_token_auth_me_rejected"


def test_old_token_on_orders_endpoint_is_rejected_not_500():
    token = _expired_token()
    r = client.post(
        "/orders",
        headers={"Authorization": f"Bearer {token}"},
        json={"items": [{"sku": "widget", "price": 5.0, "qty": 1}]},
    )
    assert r.status_code != 500, "expired_token_orders_not_500"
    assert r.status_code in (401, 403), "expired_token_orders_rejected"
