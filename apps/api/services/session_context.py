"""A browser session can move only between the identity's own live sign-in choices."""
from sqlalchemy import select

from apps.api import auth, models as m
from apps.api.db import bind_organisation
from apps.api.errors import require
from packages.contracts import schemas as s
from packages.domain.time import aware

from . import auth_configuration
from .agent_grants import lock_agent_identity


def _eligible_departments(db, session, identity, settings, *, lock_department_id=None, proposed=None):
    if (session is None or session.revoked or session.support_grant_id is not None or identity is None
            or identity.disabled or identity.id != session.identity_id):
        return set()
    held, _ = auth.active_department_roles(db, identity.id, lock_department_id=lock_department_id)
    candidates = set(held) if proposed is None else {proposed}
    config = auth_configuration.current(db, settings)
    if session.auth_method == "password":
        if not auth.password_login_enabled(settings) or not auth_configuration.local_password_usable(db, identity, settings):
            return set()
        if auth_configuration.password_requires_admin(config, identity.id):
            return candidates & auth.admin_departments(held)
        return candidates
    if (session.auth_method == "oidc" and config.institutional_enabled and config.mode != "password_only"
            and any(link.identity_id == identity.id and link.issuer == config.issuer
                    for link in config.institutional_bindings)):
        return candidates
    return set()


def method_allowed(db, session, identity, department_id, settings):
    """Check a proposed membership's method only. Recovery always needs an existing local admin grant."""
    return department_id in _eligible_departments(db, session, identity, settings, proposed=department_id)


def choices(db, actor, settings):
    auth.refuse_support_change(actor)
    session = db.get(m.Session, actor.session_id)
    allowed = _eligible_departments(db, session, db.get(m.Identity, actor.identity_id), settings)
    rows = db.execute(select(m.Organisation.id.label("organisation_id"), m.Organisation.name.label("organisation_name"),
                             m.Department.id, m.Department.name, m.Department.session_idle_minutes,
                             m.Department.session_idle_unlimited, m.Department.session_max_hours,
                             m.Department.session_max_unlimited)
                      .select_from(m.Organisation)
                      .join(m.Department, m.Department.organisation_id == m.Organisation.id)
                      .where(m.Department.id.in_(allowed))
                      .order_by(m.Organisation.name, m.Organisation.id, m.Department.name, m.Department.id))
    organisations = {}
    moment = m.now()
    for row in rows:
        deadline = auth.session_expiry(aware(session.created_at), moment, *auth.session_limits(row, settings))
        if deadline is not None and deadline <= moment:
            continue
        if row.organisation_id not in organisations:
            organisations[row.organisation_id] = s.ContextOrganisation(
                id=row.organisation_id, name=row.organisation_name, departments=[])
        organisations[row.organisation_id].departments.append(s.OIDCDepartment(id=row.id, name=row.name))
    current = s.SessionContext(organisation_id=actor.organisation_id, department_id=actor.department_id)
    return s.SessionContexts(organisations=list(organisations.values()), current=current)


def switch(db, expected, token, csrf, target, settings, correlation_id):
    # Fence identity-wide sign-out, then competing refresh/logout, before rechecking the original cookie pair.
    lock_agent_identity(db, expected.identity_id)
    old = auth.lock_presented_session(db, expected, token)
    actor = auth.session_actor(db, token, csrf, settings)
    identity = db.get(m.Identity, actor.identity_id)
    allowed = _eligible_departments(db, old, identity, settings, lock_department_id=target.department_id)
    organisation_id = db.scalar(select(m.Department.organisation_id).where(
        m.Department.id == target.department_id, m.Department.id.in_(allowed)))
    require(organisation_id == target.organisation_id, "NOT_FOUND", "Department not found", 404)

    # Only the validated destination is ever bound to this transaction. No tenant setting is cleared or replaced.
    bind_organisation(db, organisation_id)
    values = auth.replace_locked_session(db, old, actor, target.department_id, settings)
    # Check the actual new session, including its roles and local person link, before committing either change.
    current = auth.authenticate(db, values["token"], values["csrf"], True, settings=settings,
                                expected_session_id=values["session_id"])
    auth.session_event(db, old, actor.person_id, "auth.sign_out", correlation_id=correlation_id, context_switch=True)
    auth.session_event(db, db.get(m.Session, current.session_id), current.person_id, "auth.sign_in",
                       correlation_id=correlation_id, context_switch=True)
    return values
