"""Reproduction: POST /validate/email reports valid for a blank email."""

from fastapi.testclient import TestClient

from app.main import app
from app.validators import is_valid_email

client = TestClient(app, raise_server_exceptions=False)


def test_validate_email_endpoint_rejects_blank_email():
    r = client.post("/validate/email", params={"email": ""})
    assert r.status_code == 200, "validate_email_blank_status"
    assert r.json() == {"valid": False}, "validate_email_blank_payload"


def test_validate_email_endpoint_rejects_missing_email():
    r = client.post("/validate/email")
    assert r.status_code in (400, 422), "validate_email_missing_status"


def test_is_valid_email_rejects_blank_string():
    assert is_valid_email("") is False, "is_valid_email_blank_false"


def test_is_valid_email_still_accepts_real_address():
    assert is_valid_email("user@example.com") is True, "is_valid_email_ok_true"
