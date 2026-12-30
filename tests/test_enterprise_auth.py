"""Focused MFA, session self-service, and context boundary coverage."""
import base64

from apps.api.services.enterprise_auth import _totp


def test_totp_is_rfc6238_deterministic():
    secret = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
    assert _totp(secret, 59) == "287082"
    assert _totp(secret, 1111111109) == "081804"


def test_mfa_passkey_and_recovery_codes_are_self_service(h):
    client = h.client("staff")
    enrolled = client.post("/api/me/mfa/webauthn/enroll", json={
        "credential_id": "synthetic-credential", "public_key": "synthetic-public-key", "label": "Laptop"})
    assert enrolled.status_code == 200, enrolled.text
    factor_id = enrolled.json()["id"]
    assert client.post("/api/me/mfa/webauthn/verify", json={
        "factor_id": factor_id, "assertion": "synthetic-assertion", "sign_count": 1}).status_code == 200
    assert client.post("/api/me/mfa/webauthn/verify", json={
        "factor_id": factor_id, "assertion": "synthetic-assertion", "sign_count": 1}).status_code == 401
    issued = client.post("/api/me/mfa/recovery-codes")
    assert issued.status_code == 200 and len(issued.json()["codes"]) == 10
    code = issued.json()["codes"][0]
    assert client.post("/api/me/mfa/recovery-codes/verify", json={"code": code}).status_code == 200
    assert client.post("/api/me/mfa/recovery-codes/verify", json={"code": code}).status_code == 401


def test_session_list_is_identity_scoped_and_current_session_cannot_be_revoked(h):
    client = h.client("staff")
    listed = client.get("/api/me/sessions")
    assert listed.status_code == 200
    rows = listed.json()["sessions"]
    assert len(rows) == 1 and rows[0]["current"] is True
    refused = client.delete(f"/api/me/sessions/{rows[0]['id']}")
    assert refused.status_code == 409
