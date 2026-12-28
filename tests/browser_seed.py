"""Reuse only immutable root scenarios; all test databases and browser contexts stay private."""
import copy
from functools import wraps


# These objects belong to the fresh Harness, not to a seeded scenario.  Everything else is
# seed-owned state and must survive a cache hit exactly as it did after the cache miss.
RUNTIME_ATTRIBUTES = frozenset({'settings', 'app', 'clients', 'cached_scenario', 'browser_auth'})


def capture_state(h):
    return {key: copy.deepcopy(value) for key, value in h.__dict__.items() if key not in RUNTIME_ATTRIBUTES}


def restore_state(h, state):
    for key in tuple(h.__dict__):
        if key not in RUNTIME_ATTRIBUTES:
            delattr(h, key)
    for key, value in state.items():
        setattr(h, key, copy.deepcopy(value))


def seeded(build):
    @wraps(build)
    def prepare(h, *args, **kw):
        cache = getattr(h, 'cached_scenario', None)
        return cache(build, *args, **kw) if cache else build(h, *args, **kw)
    return prepare


SESSION_COOKIE_NAMES = ('rota_session', '__Host-rota')
CSRF_COOKIE_NAMES = ('rota_csrf', '__Host-rota_csrf')


def _cookie(cookies, names):
    for name in names:
        value = cookies.get(name) if hasattr(cookies, 'get') else None
        if value:
            return value
    return None


def organisation_cache_key(harness):
    """Identify the tenant and department whose seeded state may be reused."""
    seed = getattr(harness, 'seed', {})
    return seed.get('organisation_id'), seed.get('department_id')


def _session_record(harness, role, cookies):
    """Return the proved session identity for seeded auth, or ``None`` when it is stale."""
    token = _cookie(cookies, SESSION_COOKIE_NAMES)
    if not token or harness is None:
        return None
    try:
        from sqlalchemy import select
        from apps.api.auth import _session_roles, digest, session_active, session_limits
        from apps.api.db import OrganisationContextError, bind_organisation, transaction
        from apps.api.models import Department, Identity, Organisation, Session

        expected_organisation, _ = organisation_cache_key(harness)
        if expected_organisation is None:
            return None
        with transaction(harness.app.state.engine) as db:
            bind_organisation(db, expected_organisation)
            row = db.execute(select(Session, Department, Organisation)
                             .join(Department, Department.id == Session.department_id)
                             .join(Organisation, Organisation.id == Department.organisation_id)
                             .where(Session.token_hash == digest(token))).first()
            if row is None:
                return None
            session, department, organisation = row
            seed = getattr(harness, 'seed', {})
            if (organisation.id, department.id) != organisation_cache_key(harness):
                return None
            expected_identity = seed.get('identities', {}).get(role)
            if expected_identity is not None and session.identity_id != expected_identity:
                return None
            csrf = _cookie(cookies, CSRF_COOKIE_NAMES)
            if not csrf or digest(csrf) != session.csrf_hash:
                return None
            identity = db.get(Identity, session.identity_id)
            if identity is None or identity.disabled or organisation.paused_at is not None:
                return None
            if not session_active(session, limits=session_limits(department, harness.settings)):
                return None
            if role not in _session_roles(db, identity.id, department.id, session.created_at):
                return None
            return (session.id, session.revision, session.identity_id, session.department_id,
                    organisation.id, session.token_hash, session.csrf_hash)
    except (AttributeError, KeyError, TypeError, OrganisationContextError):
        return None


def auth_cache_key(harness, auth):
    """Fingerprint cached auth against the restored DB, session rows, and tenant key."""
    if not isinstance(auth, dict):
        return None
    rows = []
    for role, cookies in sorted(auth.items()):
        if not cookies:
            continue
        record = _session_record(harness, role, cookies)
        if record is None:
            return None
        rows.append((role, record))
    return organisation_cache_key(harness), tuple(rows)


def auth_cache_valid(harness, auth):
    return auth_cache_key(harness, auth) is not None


def authenticated(context, origin, cookies):
    if not cookies:
        return False
    context.add_cookies([{'name': name, 'value': value, 'url': origin} for name, value in cookies.items()])
    if context.request.get(origin + '/api/me').ok:
        return True
    context.clear_cookies()
    return False


def storage_state(origin, cookies, *, harness=None, role=None):
    """Convert a proved seeded role's cookies into Playwright storage state.

    Browser journeys reuse a session created by the harness.  A direct database proof prevents a
    stale database, session, or organisation key from silently entering a new browser context.
    Explicit credentials and form-auth helpers continue to use their existing login paths.
    """
    if not cookies or (harness is not None and (role is None or not auth_cache_valid(harness, {role: cookies}))):
        return None
    return {'cookies': [{'name': name, 'value': value, 'url': origin} for name, value in cookies.items()],
            'origins': []}
