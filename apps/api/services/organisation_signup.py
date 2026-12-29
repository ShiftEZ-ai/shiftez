"""Public organisation signup state, verification and idempotent promotion."""
import secrets
from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import delete, select

from apps.api import models as m
from apps.api.auth import digest
from apps.api.errors import require
from packages.domain.time import aware

from . import accounts
from .common import history
from .organisations import provision

SIGNUP_TOKEN_INVALID = "The signup link is invalid or has expired"


def _email(value: str) -> str:
    return value.strip().casefold()


def _audit(db, signup, action, correlation_id, *, organisation_id=None, **detail):
    db.add(m.OrganisationSignupAudit(signup_id=signup.id, action=action,
                                     email_hash=digest("signup-email:" + signup.email_normalized),
                                     organisation_id=organisation_id, correlation_id=correlation_id, detail=detail))


def _prune(db, moment):
    """Remove expired pending rows after their verification window, retaining the audit row."""
    stale = list(db.scalars(select(m.OrganisationSignup).where(
        m.OrganisationSignup.status == "pending", m.OrganisationSignup.token_expires_at <= moment)))
    for signup in stale:
        signup.status, signup.revision = "expired", signup.revision + 1
        _audit(db, signup, "expired", None)


def request(db, value, settings, correlation_id):
    """Create one pending request, returning the raw token only to the delivery boundary."""
    moment = m.now()
    normalized = _email(value.email)
    _prune(db, moment)
    existing = db.scalar(select(m.OrganisationSignup).where(
        m.OrganisationSignup.email_normalized == normalized,
        m.OrganisationSignup.status == "pending").order_by(m.OrganisationSignup.created_at.desc()).limit(1))
    if existing is not None:
        return {"signup_id": existing.id, "status": "already_pending", "expires_at": aware(existing.token_expires_at),
                "verification_token": None}
    token = secrets.token_urlsafe(32)
    signup = m.OrganisationSignup(email=value.email.strip(), email_normalized=normalized,
        organisation_name=value.organisation_name.strip(), department_name=value.department_name.strip(),
        display_name=value.display_name.strip(), timezone=value.timezone, week_start=value.week_start,
        terms_version=value.terms_version, privacy_version=value.privacy_version, consented_at=moment,
        token_hash=digest(token),
        token_expires_at=moment + timedelta(hours=getattr(settings, "signup_verification_hours", 24)))
    db.add(signup)
    db.flush()
    _audit(db, signup, "requested", correlation_id,
           terms_version=signup.terms_version, privacy_version=signup.privacy_version)
    db.info["signup_verification_token"] = token
    return {"signup_id": signup.id, "status": "pending", "expires_at": aware(signup.token_expires_at),
            "verification_token": token}


def _bootstrap_admin(db, signup, department, settings):
    """Create the first managed sign-in using the same one-time link implementation as invitations."""
    username = "signup-" + signup.id.replace("-", "")[:24]
    identity = m.Identity(issuer=accounts.LOCAL_ISSUER, subject=accounts.PENDING + username,
                          display_name=signup.display_name)
    db.add(identity)
    db.flush()
    account = m.Account(identity_id=identity.id, username=username, email=signup.email)
    db.add(account)
    actor = SimpleNamespace(identity_id=identity.id, department_id=department.id,
                            organisation_id=department.organisation_id,
                            roles=frozenset({"admin", "installation_admin", "operator"}), person_id=None)
    from .independence import today
    for role in ("admin", "installation_admin"):
        binding = m.RoleBinding(department_id=department.id, identity_id=identity.id, role=role,
                                starts_on=today(db, department.id))
        db.add(binding)
        history(db, actor, "access", binding, "Self-serve organisation signup")
    link = accounts.issue_link(db, actor, identity.id, "invite", settings)
    accounts.written(lambda: accounts.store(settings).create(username, signup.display_name, signup.email))
    return identity, link


def promote(db, signup, settings, correlation_id):
    """Provision exactly once. Retries return the original organisation and department."""
    if signup.organisation_id:
        department = db.scalar(select(m.Department).where(m.Department.organisation_id == signup.organisation_id)
                               .order_by(m.Department.created_at, m.Department.id).limit(1))
        require(department is not None, "SIGNUP_PROVISION_INCOMPLETE", "Signup provisioning is incomplete", 503)
        return {"organisation_id": signup.organisation_id, "department_id": department.id, "status": "promoted"}
    organisation, department = provision(db, name=signup.organisation_name, timezone=signup.timezone,
                                         week_start=signup.week_start, department_name=signup.department_name)
    _bootstrap_admin(db, signup, department, settings)
    moment = m.now()
    signup.organisation_id, signup.status, signup.verified_at = organisation.id, "promoted", moment
    signup.revision += 1
    _audit(db, signup, "promoted", correlation_id, organisation_id=organisation.id)
    return {"organisation_id": organisation.id, "department_id": department.id, "status": "promoted"}


def verify(db, token, settings, correlation_id):
    token_hash = digest(token)
    signup = db.scalar(select(m.OrganisationSignup).where(m.OrganisationSignup.token_hash == token_hash)
                       .with_for_update())
    require(signup is not None, "SIGNUP_TOKEN_INVALID", SIGNUP_TOKEN_INVALID, 404)
    if signup.status == "promoted" or signup.token_used_at is not None:
        require(False, "SIGNUP_TOKEN_USED", "This signup link has already been used", 409)
    if signup.status == "expired" or aware(signup.token_expires_at) <= m.now():
        signup.status, signup.revision = "expired", signup.revision + 1
        _audit(db, signup, "expired", correlation_id)
        require(False, "SIGNUP_TOKEN_EXPIRED", SIGNUP_TOKEN_INVALID, 404)
    signup.token_used_at, signup.revision = m.now(), signup.revision + 1
    return promote(db, signup, settings, correlation_id)


def prune_expired(db):
    """Worker/maintenance hook for removing expired unfinished signups after audit is written."""
    moment = m.now()
    pending = list(db.scalars(select(m.OrganisationSignup).where(
        m.OrganisationSignup.status == "pending", m.OrganisationSignup.token_expires_at <= moment).limit(500)))
    for signup in pending:
        signup.status, signup.revision = "expired", signup.revision + 1
        _audit(db, signup, "expired", None)
    db.flush()
    return db.execute(delete(m.OrganisationSignup).where(m.OrganisationSignup.status == "expired")).rowcount
