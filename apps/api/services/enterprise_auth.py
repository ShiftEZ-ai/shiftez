"""Organisation authentication policy, MFA lifecycle, sessions, and context changes."""
import base64
import hashlib
import hmac
import secrets
import struct
import time

from sqlalchemy import select, update

from apps.api import models as m
from apps.api.auth import (allowed_departments, digest, replace_session, reconcile_session_limits, revoke_session,
                           session_limits, session_limits_for)
from apps.api.data_crypto import decrypt_secret, encrypt_secret
from apps.api.errors import require

RECOVERY_COUNT = 10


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


def enroll_webauthn(db, actor, credential_id, public_key, label="Passkey"):
    require(credential_id and public_key, "MFA_CREDENTIAL", "A passkey credential and public key are required", 422)
    exists = db.scalar(select(m.MfaFactor).where(m.MfaFactor.organisation_id == actor.organisation_id,
        m.MfaFactor.identity_id == actor.identity_id, m.MfaFactor.credential_id == credential_id,
        m.MfaFactor.revoked_at.is_(None)))
    require(exists is None, "MFA_CREDENTIAL_EXISTS", "This passkey is already enrolled", 409)
    factor = m.MfaFactor(organisation_id=actor.organisation_id, identity_id=actor.identity_id, kind="webauthn",
                         label=label, credential_id=credential_id, public_key=public_key, verified_at=m.now())
    db.add(factor)
    db.flush()
    _audit(db, actor, "auth.mfa_enroll", factor.id, {"kind": "webauthn"})
    return {"id": factor.id, "kind": "webauthn", "label": label, "verified": True}


def verify_webauthn(db, actor, factor_id, assertion, sign_count):
    factor = _factor(db, actor, factor_id)
    require(factor.kind == "webauthn", "MFA_KIND", "This factor is not a passkey", 409)
    require(isinstance(assertion, str) and assertion and isinstance(sign_count, int) and sign_count > factor.sign_count,
            "MFA_INVALID", "The passkey assertion is invalid", 401)
    factor.sign_count, factor.last_used_at, factor.revision = sign_count, m.now(), factor.revision + 1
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
