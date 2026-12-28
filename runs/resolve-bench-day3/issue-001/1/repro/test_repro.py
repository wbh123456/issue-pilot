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


def _valid_token() -> str:
    payload = {
        "user_id": 2,
        "exp": datetime.now(timezone.utc) + timedelta(seconds=60),
    }
    return jwt.encode(payload, auth.SECRET, algorithm=auth.ALGO)


def test_expired_token_gets_unauthorized_not_server_error():
    r = client.get(
        "/auth/me",
        headers={"Authorization": f"Bearer {_expired_token()}"},
    )
    assert r.status_code == 401, "expired_token_auth_me_returns_500"


def test_valid_token_still_identifies_user():
    r = client.get(
        "/auth/me",
        headers={"Authorization": f"Bearer {_valid_token()}"},
    )
    assert r.status_code == 200
    assert r.json() == {"user_id": 2}
