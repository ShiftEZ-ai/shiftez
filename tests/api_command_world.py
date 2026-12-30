"""One database copy per command case, with every actor of the authorisation sweep already signed in (Refs #109).

The world is the seeded department, a sibling department of the same organisation and a second organisation. Each
holds one sign-in per role in ROLE_NAMES. It is built once per module; every case then starts from a fresh copy.
On PostgreSQL the requests run as the production-shaped non-owner role, and set-up and digests use the owner."""
from contextlib import ExitStack, contextmanager
import copy
from datetime import date
import re
import secrets
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.engine import make_url

from apps.api import models as m
from apps.api.auth import PASSWORDS, digest
from apps.api.db import make_engine, transaction
from apps.api.services.auth_assurance import PHISHING_RESISTANT
from packages.contracts import schemas as s
from .api_security_support import ActorClient
from .conftest import TEST_PASSWORD, Harness, postgres_database
from .governance_support import add_department_people, identity
from .test_organisation_isolation import OTHER, create_sibling_department, second_organisation
from .test_postgres_roles import apply_grants
from .unit_seed import _backup_sqlite

LOCAL, SIBLING = 'local_', 'sibling_'
NONMEMBER = 'sweep_nonmember'
SCOPES = {'organisation': OTHER, 'sibling': SIBLING}


def sign_in(app, origin, username):
    with TestClient(app, base_url=origin) as client:
        reply = client.post('/auth/login', headers={'origin': origin}, json={'username': username, 'password': TEST_PASSWORD})
        assert reply.status_code == 200, reply.text
        with transaction(app.state.engine, write=True) as db:
            session = db.scalar(select(m.Session).where(m.Session.token_hash == digest(client.cookies['rota_session'])))
            privileged = db.scalar(select(m.RoleBinding.id).where(
                m.RoleBinding.identity_id == session.identity_id,
                m.RoleBinding.role.in_(('operator', s.INSTALLATION_ADMIN_ROLE)),
                m.RoleBinding.revoked.is_(False)))
            if privileged:
                session.auth_assurance = PHISHING_RESISTANT
                session.auth_assurance_at = m.now()
        return client.cookies['rota_session'], client.cookies['rota_csrf']


def refresh_privileged_assurance(h, cookies):
    """Refresh assurance in restored snapshots for the synthetic privileged sessions only."""
    tokens = [token for token, _ in cookies.values()]
    if not tokens:
        return
    with transaction(h.app.state.engine, write=True) as db:
        sessions = list(db.scalars(select(m.Session).where(
            m.Session.token_hash.in_([digest(token) for token in tokens]))))
        for session in sessions:
            privileged = db.scalar(select(m.RoleBinding.id).where(
                m.RoleBinding.identity_id == session.identity_id,
                m.RoleBinding.role.in_(('operator', s.INSTALLATION_ADMIN_ROLE)),
                m.RoleBinding.revoked.is_(False)))
            if privileged:
                session.auth_assurance = PHISHING_RESISTANT
                session.auth_assurance_at = m.now()


def build_world(h):
    """Add the two neighbouring scopes and one linked member or role holder per role; return their session cookies."""
    engine, department = h.app.state.engine, h.seed['department_id']
    with transaction(engine, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
    h.seed['identities'].update(other['identities'])
    sibling = create_sibling_department(h)
    with transaction(engine, write=True) as db:
        local, neighbour = (m.Person(organisation_id=h.seed['organisation_id'], display_name=name)
                            for name in ('Fictional extra member', 'Fictional sibling member'))
        add_department_people(h, db, [local])
        db.add(neighbour)
        db.flush()
        people = {LOCAL: local.id, SIBLING: neighbour.id}
        # Every neighbour is on its own department's roster, so that it can stand in for a person of this one.
        for scope, members in ((sibling['id'], [neighbour.id]), (other['department_id'], other['people'])):
            rank = m.Category(department_id=scope, name='Synthetic neighbour rank', starts_on=date(2020, 1, 1))
            db.add(rank)
            db.flush()
            db.add_all(m.Membership(department_id=scope, person_id=person, category_id=rank.id, starts_on=date(2020, 1, 1))
                       for person in members)
        # Creating the sibling made the seeded administrator its first one: keep that sign-in to one department.
        db.scalar(select(m.RoleBinding).where(m.RoleBinding.department_id == sibling['id'],
            m.RoleBinding.identity_id == h.seed['identities']['admin'])).revoked = True
    for prefix, scope in ((LOCAL, department), (SIBLING, sibling['id']), (OTHER, other['department_id'])):
        for role in s.ROLE_NAMES:
            if prefix + role not in h.seed['identities']:
                identity(h, prefix + role, [role], people.get(prefix) if role == 'staff' else None, scope)
    member = identity(h, NONMEMBER, ['staff'])
    origin = h.settings.public_origin
    cookies = {name: sign_in(h.app, origin, name)
               for name in (NONMEMBER, *(prefix + role for prefix in (LOCAL, SIBLING, OTHER) for role in s.ROLE_NAMES))}
    with transaction(engine, write=True) as db:
        db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == member)).revoked = True
    h.seed['neighbours'] = {
        'organisation': {'organisation_id': other['organisation_id'], 'department_id': other['department_id']},
        'sibling': {'organisation_id': h.seed['organisation_id'], 'department_id': sibling['id']}}
    return cookies


class CommandWorld:
    """`setup` prepares and inspects records as the database owner; `client(name)` sends requests as one actor."""

    def __init__(self, setup, api, cookies):
        self.setup, self.api, self.cookies = setup, api, dict(cookies)
        refresh_privileged_assurance(setup, self.cookies)
        if api is not setup:
            refresh_privileged_assurance(api, self.cookies)
        self._stack = ExitStack()
        self._transport = self._stack.enter_context(
            TestClient(api.app, base_url=api.settings.public_origin, follow_redirects=False))

    def client(self, name):
        if name in self.setup.clients:  # the session the case prepared its records with
            cookies = self.setup.clients[name].cookies
            return ActorClient(self._transport, cookies['rota_session'], cookies['rota_csrf'])
        if name not in self.cookies:
            self.cookies[name] = sign_in(self.api.app, self.api.settings.public_origin, name)
        return ActorClient(self._transport, *self.cookies[name])

    @property
    def anonymous(self):
        self._transport.cookies.clear()
        return self._transport

    @property
    def owner(self):
        return self.setup.app.state.engine

    def close(self):
        self._stack.close()


def _release(*harnesses):
    for h in harnesses:
        for client in h.clients.values():
            client.close()
        h.clients.clear()
        h.app.state.engine.dispose()


@contextmanager
def sqlite_worlds(folder, template_path, seed):
    base, live = folder / 'world.db', folder / 'live.db'
    _backup_sqlite(template_path, base)
    builder = Harness('sqlite:///' + str(base), seed)
    try:
        cookies = build_world(builder)
        seed = copy.deepcopy(builder.seed)
    finally:
        _release(builder)

    @contextmanager
    def world():
        for old in folder.glob('live.db*'):
            old.unlink()
        _backup_sqlite(base, live)
        h = Harness('sqlite:///' + str(live), seed)
        current = CommandWorld(h, h, cookies)
        try:
            yield current
        finally:
            current.close()
            _release(h)
    yield world


@contextmanager
def runtime_roles(engine, schema):
    """The API's restricted role with the shipped grants, for this module's private databases only."""
    name, password = 'rota_rt_' + uuid.uuid4().hex, secrets.token_hex(32)
    worker = name + '_worker'
    limits = ' NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS'
    with engine.begin() as db:
        db.execute(text("SELECT set_config('rota.test_role_password', :secret, true)"), {'secret': password})
        db.execute(text('CREATE ROLE ' + name + ' LOGIN' + limits))
        db.execute(text("DO $$ BEGIN EXECUTE format('ALTER ROLE %I PASSWORD %L', '" + name
                        + "', current_setting('rota.test_role_password')); END $$"))
        db.execute(text('CREATE ROLE ' + worker + ' NOLOGIN' + limits))
    apply_grants(engine, schema, name, worker_role=worker)
    yield {'username': name, 'password': password}


@contextmanager
def administration(worker_url):
    engine = make_engine(worker_url)
    try:
        with engine.begin() as db:
            yield db
    finally:
        engine.dispose()


@contextmanager
def postgres_worlds(worker_url, template):
    template_url, seed = template
    parsed = make_url(template_url)
    schema = re.search(r'rota_test_[0-9a-f]{32}', str(parsed.query['options']))[0]

    def scoped(url):
        return make_url(url).update_query_dict(parsed.query)

    roles = []
    try:
        with postgres_database(worker_url, 'rota_template_' + uuid.uuid4().hex, parsed.database) as url:
            base = make_url(url).database
            builder = Harness(scoped(url).render_as_string(hide_password=False), seed)
            try:
                cookies = build_world(builder)
                seed = copy.deepcopy(builder.seed)
                with runtime_roles(builder.app.state.engine, schema) as login:
                    roles = [login['username'], login['username'] + '_worker']
            finally:
                _release(builder)
            with administration(worker_url) as db:  # a template may have no session left, such as a background reader's
                db.execute(text('SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :base'), {'base': base})

            @contextmanager
            def world():
                with postgres_database(worker_url, 'rota_test_' + uuid.uuid4().hex, base) as fresh:
                    owner = Harness(scoped(fresh).render_as_string(hide_password=False), seed)
                    api = Harness(scoped(fresh).set(**login).render_as_string(hide_password=False), owner.seed)
                    api.seed = owner.seed
                    with api.app.state.engine.connect() as db:
                        assert db.scalar(text('SELECT current_user')) == login['username']
                        assert not db.scalar(text('SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user'))
                    current = CommandWorld(owner, api, cookies)
                    try:
                        yield current
                    finally:
                        current.close()
                        _release(api, owner)
            yield world
    finally:
        if roles:
            with administration(worker_url) as db:
                for name in reversed(roles):
                    db.execute(text('DROP ROLE ' + name))
