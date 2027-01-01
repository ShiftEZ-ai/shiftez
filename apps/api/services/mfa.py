"""Organisation-scoped authenticator setup and the common session issuance gate."""
import base64
import hmac
import re
import secrets
from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import select, update

from apps.api import models as m
from apps.api.auth import digest, purpose_key
from apps.api.data_crypto import configured_data_key, decrypt_secret, encrypt_secret
from apps.api.db import bind_organisation
from apps.api.errors import Problem, require
from packages.domain.time import aware
from . import audit_log, organisation_settings

STEP = 30
VALIDITY = timedelta(minutes=5)
INVALID = "The code is invalid or already used. Try a new code."


def factor_for(db, organisation_id, identity_id):
    bind_organisation(db, organisation_id)
    return db.scalar(select(m.MfaFactor).where(m.MfaFactor.organisation_id == organisation_id,
                                               m.MfaFactor.identity_id == identity_id))


def _audit(db, department_id, identity_id, action, factor, method):
    actor = SimpleNamespace(department_id=department_id, organisation_id=factor.organisation_id, identity_id=identity_id)
    audit_log.record_event(db, actor, action, target_id=factor.id, target_type="authenticator",
                           reason="Two-step sign-in", detail={"identity_id": identity_id, "method": method})


def _totp(secret, counter):
    # Authenticator apps default to six digits, SHA-1 HMAC and a 30-second period (RFC 6238).
    mac = hmac.digest(base64.b32decode(secret), counter.to_bytes(8, "big"), "sha1")
    offset = mac[-1] & 15
    value = int.from_bytes(mac[offset:offset + 4], "big") & 0x7fffffff
    return f"{value % 1_000_000:06d}"


def _counter(secret, code, previous=-1):
    step = int(m.now().timestamp()) // STEP
    for counter in (step + 1, step, step - 1):
        if counter > previous and hmac.compare_digest(_totp(secret, counter), code):
            return counter
    raise Problem(401, "MFA_INVALID", INVALID)


def _context(organisation_id, identity_id):
    return f"totp:v1:{organisation_id}:{identity_id}"


def _consume(db, factor, code, settings, department_id):
    if len(code) == 6:
        try:
            secret = decrypt_secret(factor.secret_encrypted, _context(factor.organisation_id, factor.identity_id), settings)
        except RuntimeError:
            raise Problem(503, "MFA_UNAVAILABLE", "Authenticator data cannot be opened. Contact your administrator.") from None
        changes = {"last_counter": _counter(secret, code, factor.last_counter)}
        method = "totp"
    else:
        hashed = digest(code.upper())
        remaining = [v for v in factor.recovery_hashes if not hmac.compare_digest(v, hashed)]
        require(len(remaining) < len(factor.recovery_hashes), "MFA_INVALID", INVALID, 401)
        changes = {"recovery_hashes": remaining}
        method = "recovery"
    # A concurrent verifier can win the update once, including on SQLite where FOR UPDATE is ignored.
    claimed = db.execute(update(m.MfaFactor).where(
        m.MfaFactor.organisation_id == factor.organisation_id, m.MfaFactor.id == factor.id,
        m.MfaFactor.revision == factor.revision).values(**changes, revision=factor.revision + 1))
    require(claimed.rowcount == 1, "MFA_INVALID", INVALID, 401)
    _audit(db, department_id, factor.identity_id, "auth.mfa_verify", factor, method)


def new_browser_token():
    return f"{int(m.now().timestamp()):08x}{secrets.token_hex(28)}"


def browser_binding(token):
    # The challenge authenticates the entire cookie, including the issue time.
    if re.fullmatch(r"[a-f0-9]{64}", token) and 0 <= m.now().timestamp() - int(token[:8], 16) < VALIDITY.total_seconds():
        return digest(token)


def verify_login(db, department, identity_id, settings, proof, flow, browser):
    """Only called after checking the department grant. An enrolled account always requires proof."""
    factor = factor_for(db, department.organisation_id, identity_id)
    retry = proof and (proof.mfa_challenge or proof.mfa_code)
    if factor is None:
        required = organisation_settings.effective(db, department.organisation_id).mfa_required
        require(not retry and not required and not (flow and flow.mfa_required), "MFA_NOT_ENROLLED",
                "Your organisation requires an authenticator. Contact your administrator.", 403)
        return
    binding = f"oidc:{flow.id}:{flow.browser_hash}" if flow else browser_binding(browser or "")
    require(binding, "MFA_REQUIRED", "Restart sign-in.", 401)
    context = f"{factor.organisation_id}:{department.id}:{identity_id}:{factor.id}:{factor.revision}:{binding}"
    challenge = hmac.digest(purpose_key(settings, b"mfa-challenge:v1"), context.encode(), "sha256").hex()
    if not retry:
        raise Problem(401, "MFA_REQUIRED", "Enter an authenticator or recovery code.", {"challenge": challenge})
    require(proof.mfa_code and hmac.compare_digest(challenge, proof.mfa_challenge or ""),
            "MFA_REQUIRED", "Restart sign-in.", 401)
    _consume(db, factor, proof.mfa_code, settings, department.id)


def enroll(db, actor, settings, data=None):
    require(actor.agent_grant_id is None and actor.support_grant_id is None, "FORBIDDEN", "Sign in directly.", 403)
    session = db.get(m.Session, actor.session_id)
    require(aware(session.created_at) + VALIDITY > m.now(), "SIGN_IN_AGAIN",
            "Sign out and sign in again before setting up an authenticator.", 409)
    require(configured_data_key(settings) is not None, "MFA_UNAVAILABLE",
            "Your administrator needs to configure the data key first.", 503)
    factor = factor_for(db, actor.organisation_id, actor.identity_id)
    context = _context(actor.organisation_id, actor.identity_id)
    # A pending setup is short-lived, tied to this session and invalidated by any factor use or replacement.
    ticket_context = f"setup:{context}:{actor.session_id}:{factor.revision if factor else 0}"
    if data is None:
        secret = base64.b32encode(secrets.token_bytes(20)).decode()
        return {"secret": secret, "ticket": encrypt_secret(secret, ticket_context, settings),
                "replacing": factor is not None}
    try:
        secret = decrypt_secret(data.ticket, ticket_context, settings)
    except RuntimeError:
        raise Problem(409, "MFA_SETUP_EXPIRED", "Start authenticator setup again from your Account menu.") from None
    counter = _counter(secret, data.code)
    if factor:
        require(data.current_code, "MFA_INVALID", INVALID, 401)
        _consume(db, factor, data.current_code, settings, actor.department_id)
    else:
        factor = m.MfaFactor(organisation_id=actor.organisation_id, identity_id=actor.identity_id)
        db.add(factor)
    codes = [secrets.token_hex(16).upper() for _ in range(10)]
    factor.secret_encrypted = encrypt_secret(secret, context, settings)
    factor.last_counter = counter
    factor.recovery_hashes = [digest(code) for code in codes]
    db.flush()
    _audit(db, actor.department_id, actor.identity_id, "auth.mfa_enroll", factor, "totp")
    return {"codes": codes}
