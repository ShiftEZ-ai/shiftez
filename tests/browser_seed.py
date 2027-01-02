"""Reuse only immutable root scenarios; all test databases and browser contexts stay private."""
import copy
from functools import wraps


# These objects belong to the fresh Harness, not to a seeded scenario.  Everything else is
# seed-owned state and must survive a cache hit exactly as it did after the cache miss.
RUNTIME_ATTRIBUTES = frozenset({'settings', 'app', 'clients', 'cached_scenario', 'browser_auth', '_claimed_browser_auth'})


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


def _prove_session(db, harness, role, cookies):
    """Return the proved ``(session, department, organisation, identity)`` tuple, or ``None``."""
    token = _cookie(cookies, SESSION_COOKIE_NAMES)
    if not token or harness is None:
        return None
    from sqlalchemy import select
    from apps.api.auth import _session_roles, digest, session_active, session_limits
    from apps.api.db import bind_organisation
    from apps.api.models import Department, Identity, Organisation, Session

    expected_organisation, _ = organisation_cache_key(harness)
    if expected_organisation is None:
        return None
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
    return session, department, organisation, identity


def _session_record(harness, role, cookies):
    """Return the proved session identity for seeded auth, or ``None`` when it is stale."""
    if not _cookie(cookies, SESSION_COOKIE_NAMES) or harness is None:
        return None
    try:
        from apps.api.db import OrganisationContextError, transaction
        with transaction(harness.app.state.engine) as db:
            proved = _prove_session(db, harness, role, cookies)
            if proved is None:
                return None
            session, department, organisation, _ = proved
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


def _issue_isolated_cookies(harness, role, source_cookies):
    """Issue a private browser Session row for a role whose harness session is already proved.

    Reuses the harness's proved authentication without sharing the same Session row, so browser
    sign-out, token refresh, or session-expiry tests never revoke ``harness.clients[role]`` or
    sibling browser contexts.
    """
    if not _cookie(source_cookies, SESSION_COOKIE_NAMES) or harness is None:
        return None
    try:
        from apps.api.auth import issue_session
        from apps.api.db import OrganisationContextError, transaction
        from apps.api.errors import Problem

        with transaction(harness.app.state.engine, write=True) as db:
            proved = _prove_session(db, harness, role, source_cookies)
            if proved is None:
                return None
            session, department, _, identity = proved
            issued = issue_session(db, identity, department.id, harness.settings,
                                   method=session.auth_method or 'password')
        session_name = next((name for name in SESSION_COOKIE_NAMES if source_cookies.get(name)), 'rota_session')
        csrf_name = next((name for name in CSRF_COOKIE_NAMES if source_cookies.get(name)), 'rota_csrf')
        return {session_name: issued['token'], csrf_name: issued['csrf']}
    except (AttributeError, KeyError, TypeError, OrganisationContextError, Problem):
        return None


def harness_storage_state(origin, harness, role):
    """Return Playwright storage state for ``role`` on ``harness``, without creating a new client.

    A first sign-in on a cached ``@seeded`` scenario reuses ``harness.browser_auth[role]`` directly
    when ``harness.clients`` does not share that session. When ``harness.clients[role]`` already
    authenticated (or a second browser context opens for the same role), a private ``Session`` row
    is issued from the proved session so browser sign-out, refresh, and expiry stay isolated.
    """
    if harness is None or getattr(harness, 'server_env', None):
        return None
    seeded_cookies = getattr(harness, 'browser_auth', {}).get(role)
    clients = getattr(harness, 'clients', {})
    claimed = getattr(harness, '_claimed_browser_auth', None)
    if seeded_cookies and role not in clients and (claimed is None or role not in claimed):
        state = storage_state(origin, seeded_cookies, harness=harness, role=role)
        if state is not None:
            if claimed is None:
                claimed = set()
                harness._claimed_browser_auth = claimed
            claimed.add(role)
            return state
        return None
    source = seeded_cookies
    if not source:
        client = clients.get(role)
        source = dict(client.cookies) if client is not None else None
    if not source:
        return None
    isolated = _issue_isolated_cookies(harness, role, source)
    if not isolated:
        return None
    return {'cookies': [{'name': name, 'value': value, 'url': origin} for name, value in isolated.items()],
            'origins': []}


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
