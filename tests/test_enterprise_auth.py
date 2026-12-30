"""Focused MFA, session self-service, and context boundary coverage."""
import base64
import hashlib
import json
from types import SimpleNamespace

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from apps.api.errors import Problem
from apps.api.services.enterprise_auth import _assertion_replay_hashes, _b64encode, _totp, verify_webauthn


def test_totp_is_rfc6238_deterministic():
    secret = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
    assert _totp(secret, 59) == "287082"
    assert _totp(secret, 1111111109) == "081804"


def _cbor_map(values):
    def integer(value):
        if 0 <= value < 24:
            return bytes([value])
        if -24 < value < 0:
            return bytes([0x20 + (-1 - value)])
        raise AssertionError(value)
    out = bytes([0xa0 | len(values)])
    for key, value in values.items():
        out += bytes([key if key >= 0 else 0x20 + (-1 - key)])
        if isinstance(value, int):
            out += integer(value)
        else:
            out += (bytes([0x40 | len(value)]) if len(value) < 24 else bytes([0x58, len(value)])) + value
    return out


def test_webauthn_assertion_verifies_origin_rp_signature_and_replay():
    private = ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_numbers()
    cose = _cbor_map({1: 2, 3: -7, -1: 1, -2: public.x.to_bytes(32, "big"), -3: public.y.to_bytes(32, "big")})
    credential = "credential-1"
    client_data = json.dumps({"type": "webauthn.get", "origin": "http://127.0.0.1:8000",
                              "challenge": "challenge"}, separators=(",", ":")).encode()
    auth_data = hashlib.sha256(b"127.0.0.1").digest() + b"\x01" + (1).to_bytes(4, "big")
    signature = private.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
    assertion = {"type": "public-key", "id": credential, "response": {
        "clientDataJSON": _b64encode(client_data), "authenticatorData": _b64encode(auth_data),
        "signature": _b64encode(signature)}}
    factor = SimpleNamespace(id="factor", kind="webauthn", organisation_id="org", identity_id="identity",
                             credential_id=credential, public_key=_b64encode(cose), origin=None, rp_id=None,
                             sign_count=0, counter_supported=True, last_assertion_hash=None, last_used_at=None,
                             revision=1, revoked_at=None)
    db = SimpleNamespace(scalar=lambda _query: factor, add=lambda _row: None, info={})
    actor = SimpleNamespace(organisation_id="org", identity_id="identity", department_id="department")
    settings = SimpleNamespace(public_origin="http://127.0.0.1:8000")
    assert verify_webauthn(db, actor, factor.id, assertion, settings=settings, challenge="challenge")["verified"]
    current_hash, legacy_hash = _assertion_replay_hashes(client_data, auth_data, signature)
    assert factor.last_assertion_hash == current_hash and factor.last_assertion_hash != legacy_hash
    try:
        verify_webauthn(db, actor, factor.id, assertion, settings=settings, challenge="challenge")
    except Problem as error:
        assert getattr(error, "code", None) == "MFA_REPLAY"
    else:
        raise AssertionError("a passkey assertion was accepted twice")


def test_webauthn_rejects_assertion_stored_with_legacy_sha256_replay_hash():
    private = ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_numbers()
    cose = _cbor_map({1: 2, 3: -7, -1: 1, -2: public.x.to_bytes(32, "big"), -3: public.y.to_bytes(32, "big")})
    credential = "legacy-zero-counter-credential"
    client_data = json.dumps({"type": "webauthn.get", "origin": "http://127.0.0.1:8000",
                              "challenge": "challenge"}, separators=(",", ":")).encode()
    auth_data = hashlib.sha256(b"127.0.0.1").digest() + b"\x01" + (0).to_bytes(4, "big")
    signature = private.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
    assertion = {"type": "public-key", "id": credential, "response": {
        "clientDataJSON": _b64encode(client_data), "authenticatorData": _b64encode(auth_data),
        "signature": _b64encode(signature)}}
    legacy_hash = hashlib.sha256(client_data + auth_data + signature).hexdigest()
    factor = SimpleNamespace(id="factor", kind="webauthn", organisation_id="org", identity_id="identity",
                             credential_id=credential, public_key=_b64encode(cose), origin=None, rp_id=None,
                             sign_count=0, counter_supported=False, last_assertion_hash=legacy_hash,
                             last_used_at=None, revision=1, revoked_at=None)
    db = SimpleNamespace(scalar=lambda _query: factor, add=lambda _row: None, info={})
    actor = SimpleNamespace(organisation_id="org", identity_id="identity", department_id="department")
    settings = SimpleNamespace(public_origin="http://127.0.0.1:8000")
    try:
        verify_webauthn(db, actor, factor.id, assertion, settings=settings, challenge="challenge")
    except Problem as error:
        assert getattr(error, "code", None) == "MFA_REPLAY"
    else:
        raise AssertionError("an assertion with a legacy SHA-256 replay hash was accepted")


def test_webauthn_zero_counter_authenticator_is_accepted_without_clone_counter_enforcement():
    private = ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_numbers()
    cose = _cbor_map({1: 2, 3: -7, -1: 1, -2: public.x.to_bytes(32, "big"), -3: public.y.to_bytes(32, "big")})
    credential = "zero-counter-credential"
    factor = SimpleNamespace(id="factor", kind="webauthn", organisation_id="org", identity_id="identity",
                             credential_id=credential, public_key=_b64encode(cose), origin=None, rp_id=None,
                             sign_count=0, counter_supported=True, last_assertion_hash=None, last_used_at=None,
                             revision=1, revoked_at=None)
    db = SimpleNamespace(scalar=lambda _query: factor, add=lambda _row: None, info={})
    actor = SimpleNamespace(organisation_id="org", identity_id="identity", department_id="department")
    settings = SimpleNamespace(public_origin="http://127.0.0.1:8000")

    def assertion(challenge, marker):
        client_data = json.dumps({"type": "webauthn.get", "origin": "http://127.0.0.1:8000",
                                  "challenge": challenge, "marker": marker}, separators=(",", ":")).encode()
        auth_data = hashlib.sha256(b"127.0.0.1").digest() + b"\x01" + (0).to_bytes(4, "big")
        signature = private.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        return {"type": "public-key", "id": credential, "response": {
            "clientDataJSON": _b64encode(client_data), "authenticatorData": _b64encode(auth_data),
            "signature": _b64encode(signature)}}

    first = assertion("challenge", "first")
    assert verify_webauthn(db, actor, factor.id, first, settings=settings, challenge="challenge")["verified"]
    assert factor.counter_supported is False and factor.sign_count == 0
    second = assertion("challenge", "second")
    assert verify_webauthn(db, actor, factor.id, second, settings=settings, challenge="challenge")["verified"]
    try:
        verify_webauthn(db, actor, factor.id, second, settings=settings, challenge="challenge")
    except Problem as error:
        assert getattr(error, "code", None) == "MFA_REPLAY"
    else:
        raise AssertionError("a zero-counter passkey assertion was accepted twice")


def test_mfa_passkey_and_recovery_codes_are_self_service(h):
    client = h.client("staff")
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
