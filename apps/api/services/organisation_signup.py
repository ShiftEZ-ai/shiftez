"""Public organisation signup state, verification and idempotent promotion."""
import secrets
from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import delete, select, text

from apps.api import models as m
from apps.api.auth import digest, login_digest
from apps.api.errors import require
from packages.contracts import schemas as s
from packages.domain.time import aware

from . import accounts
from .common import history
from .organisations import provision

SIGNUP_TOKEN_INVALID = "The signup link is invalid or has expired"


def _email(value: str) -> str:
    return value.strip().casefold()


def _audit(db, signup, action, correlation_id, settings, *, organisation_id=None, **detail):
    db.add(m.OrganisationSignupAudit(signup_id=signup.id, action=action,
                                     email_hash=login_digest("signup-email:" + signup.email_normalized, settings),
                                     organisation_id=organisation_id, correlation_id=correlation_id, detail=detail))


def _lock_email(db, normalized):
    """Serialize pending-signup decisions for one normalized address across API instances."""
    if db.bind.dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('organisation-signup'), hashtext(:email))"),
                   {"email": normalized})


def _prune(db, moment, settings):
    """Remove expired pending rows after their verification window, retaining the audit row."""
    stale = list(db.scalars(select(m.OrganisationSignup).where(
        m.OrganisationSignup.status == "pending", m.OrganisationSignup.token_expires_at <= moment)
        .with_for_update()))
    for signup in stale:
        signup.status, signup.revision = "expired", signup.revision + 1
        _audit(db, signup, "expired", None, settings)


def request(db, value, settings, correlation_id):
    """Create one pending request, returning the raw token only to the delivery boundary."""
    moment = m.now()
    normalized = _email(value.email)
    _lock_email(db, normalized)
    _prune(db, moment, settings)
    existing = db.scalar(select(m.OrganisationSignup).where(
        m.OrganisationSignup.email_normalized == normalized,
        m.OrganisationSignup.status == "pending").order_by(m.OrganisationSignup.created_at.desc()).limit(1)
        .with_for_update())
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
    _audit(db, signup, "requested", correlation_id, settings,
           terms_version=signup.terms_version, privacy_version=signup.privacy_version)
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
    accounts.issue_link(db, actor, identity.id, "invite", settings)
    link = db.info.pop("one_time_link")
    accounts.written(lambda: accounts.store(settings).create(username, signup.display_name, signup.email))
    return identity, link


def _ensure_trial_subscription(db, organisation, department):
    """Attach one bounded trial using the first configured trial plan, with a safe platform default if none exists."""
    subscription = db.scalar(select(m.OrganisationSubscription).where(
        m.OrganisationSubscription.organisation_id == organisation.id).with_for_update())
    if subscription is not None:
        return subscription
    plan = db.scalar(select(m.BillingPlan).where(m.BillingPlan.available.is_(True),
                                                 m.BillingPlan.trial_days > 0)
                     .order_by(m.BillingPlan.price_minor, m.BillingPlan.created_at, m.BillingPlan.id).limit(1)
                     .with_for_update())
    if plan is None:
        plan = m.BillingPlan(name="Self-serve trial", description="Default trial for public organisation signup",
                             currency="USD", interval="month", price_minor=0, person_price_minor=0,
                             trial_days=14, limits={"people": 50, "departments": 5}, available=True)
        db.add(plan)
        db.flush()
    terms = s.PlanTerms.model_validate({key: getattr(plan, key) for key in s.PlanTerms.model_fields}).model_dump(mode="json")
    from .independence import today
    day = today(db, department.id)
    subscription = m.OrganisationSubscription(organisation_id=organisation.id, plan_id=plan.id, terms=terms,
                                              started_on=day, trial_ends_on=day + timedelta(days=plan.trial_days))
    db.add(subscription)
    db.flush()
    return subscription


def promote(db, signup, settings, correlation_id):
    """Provision exactly once. Retries return the original organisation and department."""
    if signup.organisation_id:
        department = db.scalar(select(m.Department).where(m.Department.organisation_id == signup.organisation_id)
                               .order_by(m.Department.created_at, m.Department.id).limit(1))
        require(department is not None, "SIGNUP_PROVISION_INCOMPLETE", "Signup provisioning is incomplete", 503)
        _ensure_trial_subscription(db, db.get(m.Organisation, signup.organisation_id), department)
        return {"organisation_id": signup.organisation_id, "department_id": department.id, "status": "promoted",
                "admin_invite_link": None}
    organisation, department = provision(db, name=signup.organisation_name, timezone=signup.timezone,
                                         week_start=signup.week_start, department_name=signup.department_name)
    _ensure_trial_subscription(db, organisation, department)
    bootstrap_result = _bootstrap_admin(db, signup, department, settings)
    admin_invite_link = bootstrap_result[1] if bootstrap_result is not None else None
    moment = m.now()
    signup.organisation_id, signup.status, signup.verified_at = organisation.id, "promoted", moment
    signup.revision += 1
    _audit(db, signup, "promoted", correlation_id, settings, organisation_id=organisation.id)
    return {"organisation_id": organisation.id, "department_id": department.id, "status": "promoted",
            "admin_invite_link": admin_invite_link}


def verify(db, token, settings, correlation_id):
    token_hash = digest(token)
    signup = db.scalar(select(m.OrganisationSignup).where(m.OrganisationSignup.token_hash == token_hash)
                       .with_for_update())
    require(signup is not None, "SIGNUP_TOKEN_INVALID", SIGNUP_TOKEN_INVALID, 404)
    if signup.status == "promoted" or signup.token_used_at is not None:
        require(False, "SIGNUP_TOKEN_USED", "This signup link has already been used", 409)
    if signup.status == "expired" or aware(signup.token_expires_at) <= m.now():
        signup.status, signup.revision = "expired", signup.revision + 1
        _audit(db, signup, "expired", correlation_id, settings)
        require(False, "SIGNUP_TOKEN_EXPIRED", SIGNUP_TOKEN_INVALID, 404)
    signup.token_used_at, signup.revision = m.now(), signup.revision + 1
    return promote(db, signup, settings, correlation_id)


def prune_expired(db, batch=500, *, settings):
    """Remove a bounded, locked batch of expired disposable signups after audit is retained."""
    if not 1 <= batch <= 500:
        raise ValueError("Signup cleanup batch must be between 1 and 500")
    moment = m.now()
    stale = list(db.scalars(select(m.OrganisationSignup).where(
        m.OrganisationSignup.status.in_(("pending", "expired")),
        m.OrganisationSignup.token_expires_at <= moment)
        .order_by(m.OrganisationSignup.token_expires_at, m.OrganisationSignup.id)
        .limit(batch).with_for_update(skip_locked=True)))
    if not stale:
        return 0
    expired_ids = [signup.id for signup in stale]
    for signup in stale:
        if signup.status == "pending":
            signup.status, signup.revision = "expired", signup.revision + 1
            _audit(db, signup, "expired", None, settings)
    db.flush()
    result = db.execute(delete(m.OrganisationSignup).where(
        m.OrganisationSignup.id.in_(expired_ids),
        m.OrganisationSignup.status.in_(("pending", "expired"))))
    return result.rowcount or 0
