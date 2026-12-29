"""GET /auth/me with an expired (old) token should be rejected, not crash."""

from datetime import datetime, timedelta, timezone

import jwt
from fastapi.testclient import TestClient

from app import auth
from app.main import app

client = TestClient(app, raise_server_exceptions=False)


def _expired_token() -> str:
    payload = {
        "user_id": 2,
        "exp": datetime.now(timezone.utc) - timedelta(seconds=60),
    }
    return jwt.encode(payload, auth.SECRET, algorithm=auth.ALGO)


def test_expired_token_returns_401_not_500():
    token = _expired_token()
    r = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401, "expired_token_status_401_marker"


def test_valid_token_still_returns_user_id():
    token = auth.create_token(user_id=2)
    r = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, "valid_token_status_200_marker"
    assert r.json() == {"user_id": 2}, "valid_token_payload_marker"
