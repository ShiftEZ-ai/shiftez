"""A browser session can move only between the identity's own live sign-in choices."""
from sqlalchemy import select

from apps.api import auth, models as m
from apps.api.db import bind_organisation
from apps.api.errors import require
from packages.contracts import schemas as s

from . import auth_configuration
from .agent_grants import lock_agent_identity


def choices(db, actor):
    auth.refuse_support_change(actor)
    allowed = auth.allowed_departments(db, db.get(m.Identity, actor.identity_id))
    rows = db.execute(select(m.Organisation.id, m.Organisation.name, m.Department.id, m.Department.name)
                      .join(m.Department, m.Department.organisation_id == m.Organisation.id)
                      .where(m.Department.id.in_(allowed))
                      .order_by(m.Organisation.name, m.Organisation.id, m.Department.name, m.Department.id))
    organisations = {}
    for org_id, org_name, department_id, name in rows:
        if org_id not in organisations:
            organisations[org_id] = s.ContextOrganisation(id=org_id, name=org_name, departments=[])
        organisations[org_id].departments.append(s.OIDCDepartment(id=department_id, name=name))
    current = s.SessionContext(organisation_id=actor.organisation_id, department_id=actor.department_id)
    return s.SessionContexts(organisations=list(organisations.values()), current=current)


def _method_allowed(db, session, identity, department_id, settings):
    if session.auth_method == "password":
        # A recovery administrator in one department has no password exception elsewhere.
        return auth.password_login_enabled(settings) and auth_configuration.password_eligible(
            db, identity, settings, password_verified=True, department_id=department_id)
    if session.auth_method == "oidc":
        config = auth_configuration.current(db, settings)
        return (config.institutional_enabled and config.mode != "password_only"
                and any(link.identity_id == identity.id and link.issuer == config.issuer
                        for link in config.institutional_bindings))
    return False


def switch(db, expected, token, csrf, target, settings, correlation_id):
    # Fence identity-wide sign-out, then competing refresh/logout, before rechecking the original cookie pair.
    lock_agent_identity(db, expected.identity_id)
    old = auth.lock_presented_session(db, expected, token)
    actor = auth.session_actor(db, token, csrf, settings)
    identity = db.get(m.Identity, actor.identity_id)
    allowed = auth.allowed_departments(db, identity)
    organisation_id = db.scalar(select(m.Department.organisation_id).where(
        m.Department.id == target.department_id, m.Department.id.in_(allowed)))
    require(organisation_id == target.organisation_id, "NOT_FOUND", "Department not found", 404)

    # Only the validated destination is ever bound to this transaction. No tenant setting is cleared or replaced.
    bind_organisation(db, organisation_id)
    require(_method_allowed(db, old, identity, target.department_id, settings),
            "SIGN_IN_AGAIN", "Sign in again to continue in this department", 409)
    values = auth.replace_locked_session(db, old, actor, target.department_id, settings)
    # Check the actual new session, including its roles and local person link, before committing either change.
    current = auth.authenticate(db, values["token"], values["csrf"], True, settings=settings,
                                expected_session_id=values["session_id"])
    auth.session_event(db, old, actor.person_id, "auth.sign_out", correlation_id=correlation_id, context_switch=True)
    auth.session_event(db, db.get(m.Session, current.session_id), current.person_id, "auth.sign_in",
                       correlation_id=correlation_id, context_switch=True)
    return values
