"""Organisation authentication policy, MFA lifecycle, sessions, and context changes."""
import base64
import json
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
from cryptography.exceptions import InvalidSignature

from sqlalchemy import select, update

from apps.api import models as m
from apps.api.auth import (allowed_departments, digest, replace_session, reconcile_session_limits, revoke_session,
                           session_limits)
from apps.api.data_crypto import decrypt_secret, encrypt_secret
from apps.api.errors import Problem, require

RECOVERY_COUNT = 10
WEBAUTHN_CHALLENGE_TTL_SECONDS = 300


def _b64decode(value):
    require(isinstance(value, str) and value, "MFA_INVALID", "The passkey assertion is invalid", 401)
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, TypeError):
        require(False, "MFA_INVALID", "The passkey assertion is invalid", 401)


def _b64encode(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


class _Cbor:
    """Small strict CBOR reader for WebAuthn's authenticator and COSE key shapes."""
    def __init__(self, value):
        self.value, self.offset = value, 0

    def read(self, size=1):
        end = self.offset + size
        require(end <= len(self.value), "MFA_INVALID", "The passkey assertion is invalid", 401)
        out = self.value[self.offset:end]
        self.offset = end
        return out

    def item(self):
        initial = self.read()[0]
        major, additional = initial >> 5, initial & 31
        if additional < 24:
            length = additional
        elif additional == 24:
            length = self.read()[0]
        elif additional == 25:
            length = int.from_bytes(self.read(2), "big")
        elif additional == 26:
            length = int.from_bytes(self.read(4), "big")
        elif additional == 27:
            length = int.from_bytes(self.read(8), "big")
        else:
            require(False, "MFA_INVALID", "The passkey assertion is invalid", 401)
        if major == 0:
            return length
        if major == 1:
            return -1 - length
        if major == 2:
            return self.read(length)
        if major == 3:
            return self.read(length).decode("utf-8")
        if major == 4:
            return [self.item() for _ in range(length)]
        if major == 5:
            result = {}
            for _ in range(length):
                key, value = self.item(), self.item()
                result[key] = value
            return result
        require(False, "MFA_INVALID", "The passkey assertion is invalid", 401)


def _cbor(value):
    reader = _Cbor(value)
    result = reader.item()
    require(reader.offset == len(value), "MFA_INVALID", "The passkey assertion is invalid", 401)
    return result


def _public_key(value):
    """Load a stored PEM/DER key or a base64url encoded COSE key."""
    require(isinstance(value, str) and value, "MFA_INVALID", "The passkey assertion is invalid", 401)
    raw = value.encode()
    if value.startswith("-----BEGIN"):
        try:
            return serialization.load_pem_public_key(raw)
        except (ValueError, TypeError):
            require(False, "MFA_INVALID", "The passkey assertion is invalid", 401)
    try:
        raw = _b64decode(value)
        try:
            return serialization.load_der_public_key(raw)
        except (ValueError, TypeError):
            cose = _cbor(raw)
    except Exception:
        require(False, "MFA_INVALID", "The passkey assertion is invalid", 401)
    require(isinstance(cose, dict), "MFA_INVALID", "The passkey assertion is invalid", 401)
    try:
        kind, algorithm = cose[1], cose[3]
        if kind == 2:  # EC2
            require(algorithm == -7, "MFA_INVALID", "The passkey assertion is invalid", 401)
            curve = {1: ec.SECP256R1(), 2: ec.SECP384R1(), 3: ec.SECP521R1()}[cose[-1]]
            point = b"\x04" + cose[-2] + cose[-3]
            return ec.EllipticCurvePublicKey.from_encoded_point(curve, point)
        if kind == 3:  # RSA
            require(algorithm == -257, "MFA_INVALID", "The passkey assertion is invalid", 401)
            return rsa.RSAPublicNumbers(int.from_bytes(cose[-1], "big"), int.from_bytes(cose[-2], "big")).public_key()
        if kind == 1 and algorithm == -8:  # OKP/Ed25519
            return ed25519.Ed25519PublicKey.from_public_bytes(cose[-2])
    except (KeyError, ValueError, TypeError):
        pass
    require(False, "MFA_INVALID", "The passkey assertion is invalid", 401)


def _origin_and_rp(settings):
    origin = getattr(settings, "public_origin", "")
    parsed = urlsplit(origin)
    require(parsed.scheme in {"http", "https"} and parsed.netloc and not parsed.path.rstrip("/"),
            "MFA_CONFIG", "Passkey verification requires a valid public origin", 503)
    return origin.rstrip("/"), parsed.hostname


def _assertion_parts(assertion):
    if isinstance(assertion, str):
        try:
            assertion = json.loads(assertion)
        except (TypeError, ValueError):
            require(False, "MFA_INVALID", "The passkey assertion is invalid", 401)
    require(isinstance(assertion, dict), "MFA_INVALID", "The passkey assertion is invalid", 401)
    response = assertion.get("response")
    require(assertion.get("type") == "public-key" and isinstance(response, dict),
            "MFA_INVALID", "The passkey assertion is invalid", 401)
    return (_b64decode(response.get("clientDataJSON")), _b64decode(response.get("authenticatorData")),
            _b64decode(response.get("signature")), assertion.get("id") or assertion.get("rawId"))


def _webauthn_sha256(value):
    """Compute the SHA-256 digest mandated by WebAuthn using the cryptography API."""
    # Protocol-required and internal replay digests, never password derivation or storage.
    digest = hashes.Hash(hashes.SHA256())  # lgtm[py/weak-cryptographic-algorithm]
    digest.update(value)
    return digest.finalize()


def _assertion_replay_hashes(client_data, authenticator_data, signature):
    """Return current and legacy internal replay digests for migration-safe matching."""
    value = client_data + authenticator_data + signature
    # This is an internal replay key, never password hashing or password storage.
    return (hashlib.blake2b(value, digest_size=32).hexdigest(),  # lgtm[py/weak-cryptographic-algorithm]
            _webauthn_sha256(value).hex())


def _policy(db, organisation_id):
    return db.scalar(select(m.OrganisationAuthPolicy).where(m.OrganisationAuthPolicy.organisation_id == organisation_id))


def effective_policy(db, organisation_id, department, settings):
    """Resolve organisation overrides first, then the existing department/deployment policy."""
    row = _policy(db, organisation_id)
    idle, maximum = session_limits(department, settings)
    return {"mfa_required": bool(row and row.mfa_required),
            "mfa_methods": list(row.mfa_methods if row else ("totp", "webauthn", "recovery")),
            "idle_minutes": None if row and row.session_idle_unlimited else (row.session_idle_minutes if row and row.session_idle_minutes is not None else idle),
            "max_hours": None if row and row.session_max_unlimited else (row.session_max_hours if row and row.session_max_hours is not None else maximum)}


def session_limits_for(db, department, settings):
    value = effective_policy(db, department.organisation_id, department, settings)
    return value["idle_minutes"], value["max_hours"]


def policy_view(db, actor, settings):
    department = db.get(m.Department, actor.department_id)
    value = effective_policy(db, actor.organisation_id, department, settings)
    row = _policy(db, actor.organisation_id)
    return {"organisation_id": actor.organisation_id, "revision": row.revision if row else 0, **value}


def save_policy(db, actor, value, settings):
    require(actor.permits("admin", "installation_admin"), "FORBIDDEN", "Authentication policy administration is restricted", 403)
    row = _policy(db, actor.organisation_id)
    expected = row.revision if row else 0
    require(value.expected_revision == expected, "STALE", "Authentication policy changed; reload and retry", 409)
    previous = policy_view(db, actor, settings)
    new_row = row is None
    if row is None:
        row = m.OrganisationAuthPolicy(organisation_id=actor.organisation_id, revision=1)
        db.add(row)
    row.mfa_required = value.mfa_required
    row.mfa_methods = list(value.mfa_methods)
    row.session_idle_minutes = value.session_idle_minutes
    row.session_max_hours = value.session_max_hours
    row.session_idle_unlimited = value.idle_unlimited
    row.session_max_unlimited = value.max_unlimited
    if not new_row:
        row.revision += 1
    db.flush()
    for department in db.scalars(select(m.Department).where(m.Department.organisation_id == actor.organisation_id)):
        reconcile_session_limits(db, department.id, (previous["idle_minutes"], previous["max_hours"]),
                                 session_limits_for(db, department, settings))
    return policy_view(db, actor, settings)


def _audit(db, actor, action, target_id, detail):
    db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id, action=action,
                        target_id=target_id, reason=action.replace("auth.", "").replace("_", " ").title(),
                        detail={"identity_id": actor.identity_id, **detail},
                        correlation_id=db.info.get("correlation_id") or "mfa"))


def _audit_identity(db, identity, department_id, action, target_id, detail):
    db.add(m.AuditEvent(department_id=department_id, actor_id=identity.id, action=action,
                        target_id=target_id, reason=action.replace("auth.", "").replace("_", " ").title(),
                        detail={"identity_id": identity.id, **detail},
                        correlation_id=db.info.get("correlation_id") or "mfa-login"))


def login_challenge(identity_id, settings, at=None, *, organisation_id=None, continuation_id=None):
    """A short-lived, server-authenticated challenge avoids storing unauthenticated login state."""
    moment = int((at if at is not None else time.time()) // WEBAUTHN_CHALLENGE_TTL_SECONDS)
    from apps.api.auth import purpose_key
    context = "" if organisation_id is None and continuation_id is None else f":{organisation_id}:{continuation_id}"
    payload = f"{identity_id}{context}:{moment}".encode()
    return _b64encode(hmac.digest(purpose_key(settings, b"webauthn-login-challenge:v1"), payload, "sha256"))


def _valid_login_challenge(identity_id, supplied, settings, *, organisation_id=None, continuation_id=None):
    require(isinstance(supplied, str), "MFA_REQUIRED", "Multi-factor authentication is required", 401)
    now = time.time()
    return any(hmac.compare_digest(supplied, login_challenge(identity_id, settings, now - offset,
                                                            organisation_id=organisation_id,
                                                            continuation_id=continuation_id))
               for offset in (0, WEBAUTHN_CHALLENGE_TTL_SECONDS))


def authenticate_login_mfa(db, identity, department, data, settings, *, challenge_context=None):
    """Verify the second factor before issue_session creates a usable login session."""
    # Password and OIDC redemption run before an authenticated organisation context exists.
    # Derive the tenant from this identity's active grant before binding it, so FORCE RLS cannot
    # turn an MFA-required organisation into the deployment default.
    from apps.api.auth import allowed_departments
    from apps.api.db import bind_organisation
    require(department.id in allowed_departments(db, identity), "FORBIDDEN", "No access to this department", 403)
    bind_organisation(db, department.organisation_id)
    policy = effective_policy(db, department.organisation_id, department, settings)
    if not policy["mfa_required"]:
        return None
    methods = set(policy["mfa_methods"])
    challenge_context = challenge_context or {}
    challenge = login_challenge(identity.id, settings, **challenge_context)
    details = {"challenge": challenge, "methods": sorted(methods), "factors": []}
    factor = None
    if data.mfa_factor_id:
        factor = db.scalar(select(m.MfaFactor).where(m.MfaFactor.id == data.mfa_factor_id,
            m.MfaFactor.organisation_id == department.organisation_id, m.MfaFactor.identity_id == identity.id,
            m.MfaFactor.revoked_at.is_(None), m.MfaFactor.verified_at.is_not(None)).with_for_update())
        require(factor is not None, "MFA_INVALID", "The selected authentication factor is invalid", 401)
    if not factor:
        details["factors"] = [{"id": row.id, "kind": row.kind, "label": row.label}
                               for row in db.scalars(select(m.MfaFactor).where(
                                   m.MfaFactor.organisation_id == department.organisation_id,
                                   m.MfaFactor.identity_id == identity.id,
                                   m.MfaFactor.revoked_at.is_(None),
                                   m.MfaFactor.verified_at.is_not(None)).order_by(m.MfaFactor.created_at, m.MfaFactor.id))]
    if data.mfa_code:
        if "recovery" in methods and len(data.mfa_code) >= 10:
            row = db.scalar(select(m.MfaRecoveryCode).where(
                m.MfaRecoveryCode.organisation_id == department.organisation_id,
                m.MfaRecoveryCode.identity_id == identity.id,
                m.MfaRecoveryCode.code_hash == digest(data.mfa_code.upper()),
                m.MfaRecoveryCode.used_at.is_(None)).with_for_update())
            require(row is not None, "MFA_RECOVERY_INVALID", "The recovery code is invalid or already used", 401)
            row.used_at, row.revision = m.now(), row.revision + 1
            _audit_identity(db, identity, department.id, "auth.mfa_recovery_use", row.id, {"login": True})
            return "recovery"
        require("totp" in methods and factor is not None and factor.kind == "totp", "MFA_INVALID",
                "A valid TOTP factor is required", 401)
        try:
            secret = decrypt_secret(factor.secret_encrypted, f"mfa:{department.organisation_id}:{identity.id}", settings)
        except RuntimeError:
            require(False, "MFA_STORAGE_UNAVAILABLE", "MFA data cannot be decrypted", 503)
        require(any(hmac.compare_digest(_totp(secret, time.time() + offset), data.mfa_code)
                    for offset in (-30, 0, 30)), "MFA_INVALID", "The verification code is invalid", 401)
        factor.last_used_at, factor.revision = m.now(), factor.revision + 1
        _audit_identity(db, identity, department.id, "auth.mfa_verify", factor.id, {"kind": "totp", "login": True})
        return "totp"
    if data.mfa_assertion is not None:
        require("webauthn" in methods and factor is not None and factor.kind == "webauthn", "MFA_INVALID",
                "A valid passkey factor is required", 401)
        require(_valid_login_challenge(identity.id, data.mfa_challenge, settings, **challenge_context), "MFA_INVALID",
                "The passkey assertion is invalid", 401)
        verify_webauthn(db, type("LoginActor", (), {"organisation_id": department.organisation_id,
            "identity_id": identity.id, "department_id": department.id})(), factor.id, data.mfa_assertion,
                        settings=settings, challenge=data.mfa_challenge)
        return "webauthn"
    raise Problem(401, "MFA_REQUIRED", "Multi-factor authentication is required", details)


def _factor(db, actor, factor_id):
    factor = db.scalar(select(m.MfaFactor).where(m.MfaFactor.id == factor_id,
        m.MfaFactor.organisation_id == actor.organisation_id, m.MfaFactor.identity_id == actor.identity_id,
        m.MfaFactor.revoked_at.is_(None)).with_for_update())
    require(factor is not None, "NOT_FOUND", "Authentication factor not found", 404)
    return factor


def _totp(secret, at=None):
    counter = int((at if at is not None else time.time()) // 30)
    key = base64.b32decode(secret.upper() + "=" * ((8 - len(secret) % 8) % 8), casefold=True)
    value = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = value[-1] & 15
    return str((struct.unpack(">I", value[offset:offset + 4])[0] & 0x7fffffff) % 1_000_000).zfill(6)


def enroll_totp(db, actor, settings, label="Authenticator"):
    secret = base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")
    try:
        stored = encrypt_secret(secret, f"mfa:{actor.organisation_id}:{actor.identity_id}", settings)
    except RuntimeError:
        require(False, "MFA_STORAGE_UNAVAILABLE", "MFA enrollment requires the configured data key", 503)
    factor = m.MfaFactor(organisation_id=actor.organisation_id, identity_id=actor.identity_id,
                         kind="totp", label=label, secret_encrypted=stored)
    db.add(factor)
    db.flush()
    _audit(db, actor, "auth.mfa_enroll", factor.id, {"kind": "totp"})
    return {"id": factor.id, "kind": "totp", "label": label, "secret": secret,
            "otpauth_uri": f"otpauth://totp/ShiftEZ:{actor.identity_id}?secret={secret}&issuer=ShiftEZ"}


def verify_totp(db, actor, factor_id, code, settings):
    factor = _factor(db, actor, factor_id)
    require(factor.kind == "totp", "MFA_KIND", "This factor is not a TOTP factor", 409)
    try:
        secret = decrypt_secret(factor.secret_encrypted, f"mfa:{actor.organisation_id}:{actor.identity_id}", settings)
    except RuntimeError:
        require(False, "MFA_STORAGE_UNAVAILABLE", "MFA data cannot be decrypted", 503)
    require(any(hmac.compare_digest(_totp(secret, time.time() + offset), code) for offset in (-30, 0, 30)),
            "MFA_INVALID", "The verification code is invalid", 401)
    factor.verified_at, factor.revision = m.now(), factor.revision + 1
    _audit(db, actor, "auth.mfa_verify", factor.id, {"kind": "totp"})
    return {"verified": True, "id": factor.id}


def enroll_webauthn(db, actor, credential_id, public_key, label="Passkey", settings=None):
    require(credential_id and public_key, "MFA_CREDENTIAL", "A passkey credential and public key are required", 422)
    require(isinstance(credential_id, str) and len(credential_id) <= 512,
            "MFA_CREDENTIAL", "The passkey credential is invalid", 422)
    _public_key(public_key)
    origin, rp_id = _origin_and_rp(settings) if settings is not None else (None, None)
    exists = db.scalar(select(m.MfaFactor).where(m.MfaFactor.organisation_id == actor.organisation_id,
        m.MfaFactor.identity_id == actor.identity_id, m.MfaFactor.credential_id == credential_id,
        m.MfaFactor.revoked_at.is_(None)))
    require(exists is None, "MFA_CREDENTIAL_EXISTS", "This passkey is already enrolled", 409)
    factor = m.MfaFactor(organisation_id=actor.organisation_id, identity_id=actor.identity_id, kind="webauthn",
                         label=label, credential_id=credential_id, public_key=public_key, origin=origin, rp_id=rp_id,
                         verified_at=m.now())
    db.add(factor)
    db.flush()
    _audit(db, actor, "auth.mfa_enroll", factor.id, {"kind": "webauthn"})
    return {"id": factor.id, "kind": "webauthn", "label": label, "verified": True}


def verify_webauthn(db, actor, factor_id, assertion, sign_count=None, settings=None, challenge=None):
    factor = _factor(db, actor, factor_id)
    require(factor.kind == "webauthn", "MFA_KIND", "This factor is not a passkey", 409)
    client_data, authenticator_data, signature, credential_id = _assertion_parts(assertion)
    require(credential_id == factor.credential_id, "MFA_INVALID", "The passkey assertion is invalid", 401)
    require(len(authenticator_data) >= 37, "MFA_INVALID", "The passkey assertion is invalid", 401)
    origin, rp_id = _origin_and_rp(settings) if settings is not None else (factor.origin, factor.rp_id)
    require(origin and rp_id, "MFA_CONFIG", "Passkey verification requires a valid origin and RP ID", 503)
    try:
        client = json.loads(client_data)
    except (ValueError, UnicodeDecodeError):
        require(False, "MFA_INVALID", "The passkey assertion is invalid", 401)
    require(client.get("type") == "webauthn.get" and client.get("origin") == origin,
            "MFA_INVALID", "The passkey assertion is invalid", 401)
    require(isinstance(challenge, str) and challenge and hmac.compare_digest(client.get("challenge", ""), challenge),
            "MFA_INVALID", "The passkey assertion is invalid", 401)
    # WebAuthn requires SHA-256 for the RP ID hash in authenticatorData. This is protocol verification, not password hashing.
    require(hmac.compare_digest(authenticator_data[:32], _webauthn_sha256(rp_id.encode())),
            "MFA_INVALID", "The passkey assertion is invalid", 401)
    flags, observed_count = authenticator_data[32], int.from_bytes(authenticator_data[33:37], "big")
    require(flags & 0x01, "MFA_INVALID", "The passkey assertion is invalid", 401)  # user present
    require(isinstance(observed_count, int) and observed_count >= 0,
            "MFA_INVALID", "The passkey assertion is invalid", 401)
    # WebAuthn allows authenticators that do not implement a signature counter to
    # report zero forever.  The first such observation opts this credential out of
    # clone-counter enforcement permanently.  The assertion hash below remains the
    # replay barrier for every credential, including zero-counter credentials.
    if getattr(factor, "counter_supported", True):
        if observed_count == 0:
            factor.counter_supported = False
        else:
            require(observed_count > factor.sign_count,
                    "MFA_REPLAY", "The passkey assertion has already been used", 401)
    # Internal replay key, not a WebAuthn protocol digest. Keep accepting the
    # previous SHA-256 format so credentials stored before the BLAKE2b switch
    # retain their replay barrier. New assertions are always written as BLAKE2b.
    assertion_hash, legacy_assertion_hash = _assertion_replay_hashes(client_data, authenticator_data, signature)
    stored_assertion_hash = factor.last_assertion_hash
    require(not (stored_assertion_hash and (
        hmac.compare_digest(assertion_hash, stored_assertion_hash)
        or hmac.compare_digest(legacy_assertion_hash, stored_assertion_hash)
    )), "MFA_REPLAY", "The passkey assertion has already been used", 401)
    key = _public_key(factor.public_key)
    # WebAuthn signs authenticatorData || SHA-256(clientDataJSON). This digest is
    # required by the W3C protocol and intentionally remains SHA-256.
    signed = authenticator_data + _webauthn_sha256(client_data)
    try:
        if isinstance(key, ec.EllipticCurvePublicKey):
            key.verify(signature, signed, ec.ECDSA(hashes.SHA256()))
        elif isinstance(key, rsa.RSAPublicKey):
            key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
        elif isinstance(key, ed25519.Ed25519PublicKey):
            key.verify(signature, signed)
        else:
            require(False, "MFA_INVALID", "The passkey assertion is invalid", 401)
    except InvalidSignature:
        require(False, "MFA_INVALID", "The passkey assertion is invalid", 401)
    if getattr(factor, "counter_supported", True):
        factor.sign_count = observed_count
    factor.last_assertion_hash = assertion_hash
    factor.last_used_at, factor.revision = m.now(), factor.revision + 1
    _audit(db, actor, "auth.mfa_verify", factor.id, {"kind": "webauthn"})
    return {"verified": True, "id": factor.id}


def issue_recovery_codes(db, actor):
    db.execute(update(m.MfaRecoveryCode).where(m.MfaRecoveryCode.organisation_id == actor.organisation_id,
        m.MfaRecoveryCode.identity_id == actor.identity_id, m.MfaRecoveryCode.used_at.is_(None)).values(used_at=m.now()))
    raw = [secrets.token_hex(5).upper() for _ in range(RECOVERY_COUNT)]
    for code in raw:
        db.add(m.MfaRecoveryCode(organisation_id=actor.organisation_id, identity_id=actor.identity_id, code_hash=digest(code)))
    _audit(db, actor, "auth.mfa_recovery_issue", actor.identity_id, {"count": len(raw)})
    return {"codes": raw}


def verify_recovery_code(db, actor, code):
    row = db.scalar(select(m.MfaRecoveryCode).where(m.MfaRecoveryCode.organisation_id == actor.organisation_id,
        m.MfaRecoveryCode.identity_id == actor.identity_id, m.MfaRecoveryCode.code_hash == digest(code),
        m.MfaRecoveryCode.used_at.is_(None)).with_for_update())
    require(row is not None, "MFA_RECOVERY_INVALID", "The recovery code is invalid or already used", 401)
    row.used_at, row.revision = m.now(), row.revision + 1
    _audit(db, actor, "auth.mfa_recovery_use", row.id, {})
    return {"verified": True}


def factors(db, actor):
    rows = db.scalars(select(m.MfaFactor).where(m.MfaFactor.organisation_id == actor.organisation_id,
        m.MfaFactor.identity_id == actor.identity_id, m.MfaFactor.revoked_at.is_(None)).order_by(m.MfaFactor.created_at, m.MfaFactor.id))
    return {"factors": [{"id": row.id, "kind": row.kind, "label": row.label, "verified": row.verified_at is not None,
                          "last_used_at": row.last_used_at} for row in rows]}


def revoke_factor(db, actor, factor_id):
    factor = _factor(db, actor, factor_id)
    factor.revoked_at, factor.revision = m.now(), factor.revision + 1
    _audit(db, actor, "auth.mfa_revoke", factor.id, {"kind": factor.kind})
    return {"revoked": True, "id": factor.id}


def list_sessions(db, actor):
    rows = db.scalars(select(m.Session).where(m.Session.identity_id == actor.identity_id,
        m.Session.revoked.is_(False)).order_by(m.Session.last_active_at.desc(), m.Session.id))
    departments = {row.id: row.name for row in db.scalars(select(m.Department).where(m.Department.organisation_id == actor.organisation_id))}
    return {"sessions": [{"id": row.id, "current": row.id == actor.session_id, "department_id": row.department_id,
                          "department_name": departments.get(row.department_id), "device": row.device_label,
                          "ip": row.ip_address, "network": row.network_label,
                          "last_seen_at": row.last_active_at or row.created_at, "created_at": row.created_at}
                         for row in rows if row.department_id in departments]}


def revoke_one(db, actor, session_id):
    require(session_id != actor.session_id, "CURRENT_SESSION", "Use sign out to end the current session", 409)
    row = db.scalar(select(m.Session).join(m.Department, m.Department.id == m.Session.department_id).where(
        m.Session.id == session_id, m.Session.identity_id == actor.identity_id,
        m.Department.organisation_id == actor.organisation_id, m.Session.revoked.is_(False)).with_for_update())
    require(row is not None, "NOT_FOUND", "Session not found", 404)
    revoke_session(row)
    _audit(db, actor, "auth.session_revoke", row.id, {"session_id": row.id})
    return {"revoked": True, "id": row.id}


def revoke_others(db, actor):
    rows = db.scalars(select(m.Session).join(m.Department, m.Department.id == m.Session.department_id).where(
        m.Session.identity_id == actor.identity_id, m.Session.id != actor.session_id,
        m.Department.organisation_id == actor.organisation_id, m.Session.revoked.is_(False)).with_for_update())
    count = 0
    for row in rows:
        revoke_session(row)
        _audit(db, actor, "auth.session_revoke", row.id, {"session_id": row.id})
        count += 1
    return {"revoked": count}


def switch_context(db, actor, department_id, settings):
    department = db.scalar(select(m.Department).where(m.Department.id == department_id,
        m.Department.organisation_id == actor.organisation_id))
    require(department is not None, "NOT_FOUND", "Department not found", 404)
    identity = db.get(m.Identity, actor.identity_id)
    require(department_id in allowed_departments(db, identity), "FORBIDDEN", "No access to this department", 403)
    values = replace_session(db, actor, department_id, settings)
    _audit(db, actor, "auth.context_switch", values["session_id"], {"department_id": department_id})
    return values
