"""Public organisation signup state, verification and idempotent promotion."""
import secrets
from datetime import timedelta

from pydantic import ValidationError
from sqlalchemy import delete, select, text

from apps.api import models as m
from apps.api.auth import Actor, digest, login_digest
from apps.api.db import bind_organisation, transaction
from apps.api.errors import Problem, require
from packages.contracts import schemas as s
from packages.domain.time import aware

from . import accounts, signup_delivery
from .common import history
from .hierarchical_settings import new_organisation_timezone
from .independence import today
from .organisations import provision

INVALID_SIGNUP_LINK = "The signup link is invalid or has expired"


def _email(value: str) -> str:
    return value.strip().casefold()


def email_key(value, settings):
    return login_digest("signup-email:" + _email(value), settings)


def _audit(db, signup, action, correlation_id, settings, *, organisation_id=None, **detail):
    db.add(m.OrganisationSignupAudit(signup_id=signup.id, action=action,
                                     email_hash=email_key(signup.email_normalized, settings),
                                     organisation_id=organisation_id, correlation_id=correlation_id, detail=detail))


def _lock_email(db, normalized):
    """Serialize pending-signup decisions for one normalized address across API instances."""
    if db.bind.dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('organisation-signup'), hashtext(:email))"),
                   {"email": normalized})


def policy(engine, settings):
    try:
        published, _ = signup_delivery.configuration(settings)
        with transaction(engine) as db:
            resolve_trial_offer(db, settings, lock=False)
        return published
    except Problem as problem:
        if problem.code not in {"SIGNUP_DISABLED", "TRIAL_UNAVAILABLE"}:
            raise
        return s.OrganisationSignupPolicy(available=False)


def _current(value, settings):
    return (value.terms_version == settings.signup_terms_version
            and value.privacy_version == settings.signup_privacy_version)


def _require_consent(value, settings):
    require(_current(value, settings), "SIGNUP_CONSENT_STALE",
            "Review and accept the current terms and privacy policy to request a new link", 409)


def _delivery(db, signup):
    # A reservation has exactly one terminal delivery event. No event means in flight or unconfirmed.
    audit = m.OrganisationSignupAudit
    return db.scalars(select(audit).where(audit.signup_id == signup.id,
                                          audit.action.in_(("mail_sent", "mail_failed")))).one_or_none()


def require_delivery(sent):
    require(sent, "SIGNUP_DELIVERY_UNAVAILABLE", "Verification email unavailable. Try again later.", 503)


def record_delivery(db, signup_id, sent, settings, correlation_id):
    signup = db.get(m.OrganisationSignup, signup_id, with_for_update=True)
    require_delivery(signup is not None and signup.status == "pending" and aware(signup.token_expires_at) > m.now())
    if (previous := _delivery(db, signup)) is not None:
        require_delivery((previous.action == "mail_sent") == sent)
        return
    _audit(db, signup, "mail_sent" if sent else "mail_failed", correlation_id, settings)


def request(db, value, settings, correlation_id):
    """Create one pending request, returning the raw token only to the delivery boundary."""
    _require_consent(value, settings)
    normalized = _email(value.email)
    _lock_email(db, normalized)
    existing = db.scalar(select(m.OrganisationSignup).where(
        m.OrganisationSignup.email_normalized == normalized,
        m.OrganisationSignup.status == "pending")
        .with_for_update().execution_options(populate_existing=True))
    offer = resolve_trial_offer(db, settings)
    zone = new_organisation_timezone(db, value.timezone)
    moment = m.now()
    if existing is not None and aware(existing.token_expires_at) > moment:
        delivery = _delivery(db, existing)
        require_delivery(delivery is not None)
        if delivery.action == "mail_failed":
            # Only an explicit failure can be retried, with a new token, after backoff and admission limits.
            require_delivery(moment >= aware(delivery.created_at) + timedelta(seconds=s.EmailSettings().retry_base_seconds))
        # A different submission cannot replace a valid link. A new lock can invalidate its zone.
        elif (delivery.action == "mail_sent" and _current(existing, settings)
              and (not zone.locked or existing.timezone == zone.value)
              and (existing.trial_plan_id, existing.trial_terms) == offer):
            return {"signup_id": existing.id, "status": "already_pending",
                    "expires_at": aware(existing.token_expires_at), "verification_token": None}
    if existing is not None:
        # Release only this address's pending slot. The worker owns global expiry cleanup.
        existing.token_expires_at = min(aware(existing.token_expires_at), moment)
        existing.status, existing.revision = "expired", existing.revision + 1
        _audit(db, existing, "expired", correlation_id, settings)
        db.flush()
    token = secrets.token_urlsafe(32)
    signup = m.OrganisationSignup(email=value.email.strip(), email_normalized=normalized,
        organisation_name=value.organisation_name.strip(), department_name=value.department_name.strip(),
        display_name=value.display_name.strip(), timezone=zone.value, week_start=value.week_start,
        terms_version=value.terms_version, privacy_version=value.privacy_version, consented_at=moment,
        trial_plan_id=offer[0], trial_terms=offer[1], token_hash=digest(token),
        token_expires_at=moment + timedelta(hours=settings.signup_verification_hours))
    db.add(signup)
    db.flush()
    _audit(db, signup, "requested", correlation_id, settings,
           terms_version=signup.terms_version, privacy_version=signup.privacy_version)
    return {"signup_id": signup.id, "status": "pending", "expires_at": aware(signup.token_expires_at),
            "verification_token": token}


def _bootstrap_admin(db, signup, department, settings):
    """Create the first managed sign-in using the same one-time link implementation as invitations."""
    username = "signup-" + signup.id.replace("-", "")[:24]
    identity = m.Identity(issuer=accounts.LOCAL_ISSUER, subject=username,
                          display_name=signup.display_name)
    db.add(identity)
    db.flush()
    account = m.Account(identity_id=identity.id, username=username, email=signup.email)
    db.add(account)
    # Only the provisioning operation may issue a protected invite. Never grant operator to the account.
    actor = Actor(identity.id, department.id, department.organisation_id, identity.display_name,
                  frozenset({"operator"}), None, "signup")
    day = today(db, department.id)
    for role in ("admin", s.INSTALLATION_ADMIN_ROLE):
        binding = m.RoleBinding(department_id=department.id, identity_id=identity.id, role=role, starts_on=day)
        db.add(binding)
        history(db, actor, "access", binding, "Self-serve organisation signup")
    accounts.issue_link(db, actor, identity.id, "invite", settings)
    link = db.info.pop("one_time_link")
    accounts.written(lambda: accounts.store(settings).create(username, signup.display_name, signup.email))
    return link


def resolve_trial_offer(db, settings, *, lock=True) -> tuple[str, dict]:
    """Reserve the operator's choice or the sole eligible trial. Only policy reads may omit the lock."""
    query = select(m.BillingPlan).where(
        m.BillingPlan.available.is_(True),
        m.BillingPlan.trial_days.between(1, s.PLAN_FIELD_LIMITS["trial_days"]))
    if settings.signup_trial_plan_id is not None:
        query = query.where(m.BillingPlan.id == settings.signup_trial_plan_id)
    if lock:
        query = query.with_for_update(read=True)
    plans = db.scalars(query.limit(2).execution_options(populate_existing=True)).all()
    unavailable = "No trial plan is available for signup"
    require(len(plans) == 1, "TRIAL_UNAVAILABLE", unavailable, 409)
    plan = plans[0]
    try:
        terms = s.PlanTerms.model_validate(plan, from_attributes=True)
    except ValidationError as error:
        raise Problem(409, "TRIAL_UNAVAILABLE", unavailable) from error
    return plan.id, terms.model_dump(mode="json")


def promote(db, signup, settings, correlation_id):
    """Provision exactly once. Retries return the original organisation and department."""
    if signup.organisation_id:
        bind_organisation(db, signup.organisation_id)
        department = db.scalar(select(m.Department).where(m.Department.organisation_id == signup.organisation_id)
                               .order_by(m.Department.created_at, m.Department.id).limit(1))
        require(department is not None, "SIGNUP_PROVISION_INCOMPLETE", "Signup provisioning is incomplete", 503)
        return {"organisation_id": signup.organisation_id, "department_id": department.id, "status": "promoted",
                "admin_invite_link": None}
    _require_consent(signup, settings)
    delivery = _delivery(db, signup)
    require_delivery(delivery is not None and delivery.action == "mail_sent")
    plan_id, terms = resolve_trial_offer(db, settings)
    require((signup.trial_plan_id, signup.trial_terms) == (plan_id, terms),
            "TRIAL_UNAVAILABLE", "The trial offer changed. Request a new signup link.", 409)
    organisation, department = provision(db, name=signup.organisation_name, timezone=signup.timezone,
                                         week_start=signup.week_start, department_name=signup.department_name)
    day = today(db, department.id)
    db.add(m.OrganisationSubscription(organisation_id=organisation.id, plan_id=plan_id,
                                      terms=terms, started_on=day,
                                      trial_ends_on=day + timedelta(days=terms["trial_days"])))
    db.flush()
    admin_invite_link = _bootstrap_admin(db, signup, department, settings)
    signup.organisation_id, signup.status = organisation.id, "promoted"
    signup.verified_at = signup.token_used_at = m.now()
    signup.revision += 1
    _audit(db, signup, "promoted", correlation_id, settings, organisation_id=organisation.id)
    return {"organisation_id": organisation.id, "department_id": department.id, "status": "promoted",
            "admin_invite_link": admin_invite_link}


def verify(db, token, settings, correlation_id):
    token_hash = digest(token)
    signup = db.scalar(select(m.OrganisationSignup).where(m.OrganisationSignup.token_hash == token_hash)
                       .with_for_update().execution_options(populate_existing=True))
    require(signup is not None, "SIGNUP_TOKEN_INVALID", INVALID_SIGNUP_LINK, 404)
    if signup.status == "promoted" or signup.token_used_at is not None:
        require(False, "SIGNUP_TOKEN_USED", "This signup link has already been used", 409)
    require(signup.status != "expired", "SIGNUP_TOKEN_EXPIRED", INVALID_SIGNUP_LINK, 404)
    if aware(signup.token_expires_at) <= m.now():
        signup.status, signup.revision = "expired", signup.revision + 1
        _audit(db, signup, "expired", correlation_id, settings)
        require(False, "SIGNUP_TOKEN_EXPIRED", INVALID_SIGNUP_LINK, 404)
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
