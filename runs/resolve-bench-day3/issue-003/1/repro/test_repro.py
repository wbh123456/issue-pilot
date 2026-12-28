"""Reproduction: POST /validate/email reports a blank email as valid."""

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app, raise_server_exceptions=False)


def test_blank_email_is_not_valid():
    r = client.post("/validate/email", params={"email": ""})
    assert r.status_code == 200, "blank_email_status_200"
    body = r.json()
    assert body["valid"] is False, "blank_email_must_be_invalid"


def test_malformed_email_is_not_valid():
    r = client.post("/validate/email", params={"email": "not-an-email"})
    assert r.status_code == 200, "malformed_email_status_200"
    assert r.json()["valid"] is False, "malformed_email_must_be_invalid"


def test_well_formed_email_is_still_valid():
    r = client.post("/validate/email", params={"email": "admin@example.com"})
    assert r.status_code == 200, "well_formed_email_status_200"
    assert r.json()["valid"] is True, "well_formed_email_must_stay_valid"
