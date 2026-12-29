"""Reproduction: blank email must not validate as a valid email address."""

from fastapi.testclient import TestClient

from app import validators
from app.main import app

client = TestClient(app, raise_server_exceptions=False)


def test_validate_email_endpoint_rejects_blank_email():
    r = client.post("/validate/email", params={"email": ""})
    assert r.status_code == 200, "blank_email_endpoint_status"
    assert r.json()["valid"] is False, "blank_email_endpoint_must_be_invalid"


def test_is_valid_email_rejects_empty_string():
    assert validators.is_valid_email("") is False, "blank_email_helper_must_be_invalid"


def test_validate_email_endpoint_accepts_real_email():
    r = client.post("/validate/email", params={"email": "user@example.com"})
    assert r.status_code == 200, "real_email_endpoint_status"
    assert r.json()["valid"] is True, "real_email_endpoint_must_be_valid"
