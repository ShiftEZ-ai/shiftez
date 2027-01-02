"""Module-scoped SQLite and PostgreSQL scenario template caches for unit tests."""
from contextlib import ExitStack, closing, contextmanager
import copy
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url

from tests.conftest import Harness, postgres_database, sqlite_harness


@pytest.fixture(scope="module")
def case_seed(tmp_path_factory):
    """Restore an explicitly named prefix into an untouched, function-scoped SQLite fixture.

    An unobserved clock change, monkeypatch or direct SQL write makes automatic prefix
    detection unsafe. Only callers that own the whole setup opt in.
    """
    entries = {}

    def prepare(h, key, build, *, configure=None):
        if type(h) is not Harness or not h.settings.database_url.startswith("sqlite:///") or h.clients:
            return build(h)
        path = Path(make_url(h.settings.database_url).database)

        if key not in entries:
            result = build(h)
            folder = tmp_path_factory.mktemp("case-seed")
            # backup also includes committed WAL frames while the original app is still alive.
            _copy_scenario(path, folder / "main.db")
            saved = {role: _snapshot_cookies(client) for role, client in h.clients.items()}
            entries[key] = folder, copy.deepcopy((result, h.seed, saved))
            return result
        folder, state = entries[key]
        result, h.seed, cookies = copy.deepcopy(state)
        h.app.state.engine.dispose()
        _copy_scenario(folder / "main.db", path)
        if configure:
            configure(h)
        for role, saved in cookies.items():
            client = TestClient(h.app, base_url=h.settings.public_origin)
            client.headers["origin"] = h.settings.public_origin
            _apply_cookies(client, saved)
            h.clients[role] = client
        _reauthenticate_expired_roles(h, tuple(cookies))
        return result

    return prepare


def seed_sqlite_scenario(folder, database_template, setup):
    """Build a template for cases that each need a fresh app and an isolated SQLite copy."""
    fixture = sqlite_harness(folder, database_template)
    harness = next(fixture)
    try:
        result = setup(harness)
        return (folder / "test.db", harness.seed), result
    finally:
        next(fixture, None)


def _backup_sqlite(source_path, destination_path):
    with closing(sqlite3.connect(source_path)) as source, closing(sqlite3.connect(destination_path)) as destination:
        source.backup(destination)


def _copy_scenario(source, destination):
    """Session activity lives in a second SQLite database and must be rewound with the main one."""
    _backup_sqlite(source, destination)
    activity = Path(f"{source}.activity.sqlite")
    target = Path(f"{destination}.activity.sqlite")
    if activity.exists():
        _backup_sqlite(activity, target)
    elif target.exists():
        # The caller has disposed its engine, so there are no writers or attached databases.
        target.unlink()


def _snapshot_cookies(client):
    return [(cookie.name, cookie.value, cookie.domain, cookie.path) for cookie in client.cookies.jar]


def _apply_cookies(client, saved_cookies):
    client.cookies.clear()
    csrf = None
    for name, value, domain, path in saved_cookies:
        client.cookies.set(name, value, domain=domain, path=path)
        if name == "rota_csrf":
            csrf = value
    if csrf is not None:
        client.headers["x-csrf-token"] = csrf


def _attach_cookies(harness, cookies_by_role):
    for role, saved_cookies in cookies_by_role.items():
        if role in harness._clients:
            _apply_cookies(harness._clients[role], saved_cookies)
        else:
            client = TestClient(harness._app, base_url=harness._settings.public_origin)
            client.headers["origin"] = harness._settings.public_origin
            _apply_cookies(client, saved_cookies)
            harness._clients[role] = client


def _session_deadline(engine, client):
    token = client.cookies.get("rota_session")
    if not token:
        return None
    from apps.api.auth import digest
    from apps.api.models import Session
    from sqlalchemy import select
    with engine.connect() as conn:
        return conn.scalar(select(Session.expires_at).where(Session.token_hash == digest(token)))


def _track_session_deadlines(harness):
    """Record expiry for cookies restored from a scenario snapshot."""
    harness._session_deadlines.clear()
    if not harness._clients:
        return
    from apps.api.auth import digest
    from apps.api.models import Session
    from sqlalchemy import select
    tokens = {
        role: digest(token)
        for role, client in harness._clients.items()
        if (token := client.cookies.get("rota_session"))
    }
    if not tokens:
        return
    with harness._app.state.engine.connect() as conn:
        rows = dict(conn.execute(
            select(Session.token_hash, Session.expires_at).where(Session.token_hash.in_(tokens.values()))
        ).all())
    for role, token_hash in tokens.items():
        if token_hash in rows:
            harness._session_deadlines[role] = rows[token_hash]


def _refresh_expired_client(harness, role):
    existing = harness._clients.get(role)
    if existing is None:
        return
    if role not in harness._session_deadlines:
        harness._session_deadlines[role] = _session_deadline(harness._app.state.engine, existing)
    deadline = harness._session_deadlines[role]
    if deadline is None:
        return
    from apps.api.models import now
    from packages.domain.time import aware
    if aware(deadline) <= aware(now()):
        existing.close()
        harness._clients.pop(role, None)
        harness._session_deadlines.pop(role, None)


def _reauthenticate_expired_roles(harness, roles):
    """Replace attached clients whose stored session has already expired at the active test clock."""
    if not roles:
        return
    from apps.api.auth import digest
    from apps.api.models import Session, now
    from packages.domain.time import aware
    from sqlalchemy import select
    tokens = {
        role: digest(token)
        for role in roles
        if (client := harness.clients.get(role)) is not None and (token := client.cookies.get("rota_session"))
    }
    if not tokens:
        return
    moment = aware(now())
    with harness.app.state.engine.connect() as conn:
        deadlines = dict(conn.execute(
            select(Session.token_hash, Session.expires_at).where(Session.token_hash.in_(tokens.values()))
        ).all())
    expired = [
        role for role, token_hash in tokens.items()
        if (deadline := deadlines.get(token_hash)) is not None and aware(deadline) <= moment
    ]
    for role in expired:
        client = harness.clients.pop(role, None)
        if client is not None:
            client.close()
    for role in expired:
        harness.client(role)


def _close_harness(harness):
    try:
        for client in list(harness.clients.values()):
            client.close()
        harness.clients.clear()
    finally:
        harness.app.state.engine.dispose()


@dataclass
class _SqliteEntry:
    db_path: Path
    result: object
    seed: dict
    cookies: dict


@dataclass
class _PgEntry:
    db_name: str
    result: object
    seed: dict
    cookies: dict


class PooledSqliteHarness(Harness):
    """Module-reused SQLite Harness that tracks pristine state for scenario template restoration."""

    def __init__(self, url, seed, pool):
        self._pool = pool
        self._session_deadlines = {}
        super().__init__(url, seed)
        self._pristine = True
        self._unit_seed_base_ready = pool.has_base_setup

    @property
    def app(self):
        self._pristine = False
        return self._app

    @app.setter
    def app(self, value):
        old = getattr(self, "_app", None)
        if old is not None and old is not value:
            for client in getattr(self, "_clients", {}).values():
                client.close()
            getattr(self, "_clients", {}).clear()
            self._session_deadlines.clear()
        self._pristine = False
        self._app = value

    @property
    def settings(self):
        return self._settings

    @settings.setter
    def settings(self, value):
        self._pristine = False
        self._settings = value

    @property
    def clients(self):
        return self._clients

    @clients.setter
    def clients(self, value):
        self._clients = value
        self._session_deadlines.clear()

    def client(self, role):
        _refresh_expired_client(self, role)
        created = role not in self._clients
        self._pristine = False
        client = super().client(role)
        if created:
            self._session_deadlines[role] = _session_deadline(self._app.state.engine, client)
        return client

    def _replace_app(self, db_path=None, seed=None, cookies=None):
        """Start the next test on a new app and engine, as `LazyPgHarness` does.

        A rewound database repeats revisions the previous test already reached, so an app that outlived the rewind
        could answer from what it cached for that test at the same revision. When an entry is supplied, restore the
        database before constructing the app. This avoids constructing an engine that is immediately disposed by the
        subsequent reset."""
        from apps.api.main import create_app
        for client in self._clients.values():
            client.close()
        self._clients.clear()
        self._session_deadlines.clear()
        self._app.state.engine.dispose()
        if db_path is not None:
            _copy_scenario(db_path, self._pool.live_db)
            self.seed = copy.deepcopy(seed)
        self._app = create_app(self._settings)
        if cookies:
            _attach_cookies(self, cookies)

    def _reset_to_entry(self, db_path, seed, cookies):
        for role in list(self._clients):
            if role not in cookies:
                self._clients.pop(role).close()
        self._app.state.engine.dispose()
        _copy_scenario(db_path, self._pool.live_db)
        self.seed = copy.deepcopy(seed)
        _attach_cookies(self, cookies)
        _track_session_deadlines(self)


class SqliteScenarioPool:
    """Builds immutable SQLite scenario templates once per module and restores them via sqlite3.backup."""

    def __init__(self, work_dir, template_path, base_seed, *, base_setup=None):
        self.work_dir = Path(work_dir)
        self.base_db = self.work_dir / "base.db"
        self.live_db = self.work_dir / "live.db"
        self.has_base_setup = base_setup is not None
        _backup_sqlite(template_path, self.base_db)
        self.base_seed = copy.deepcopy(base_seed)
        self.base_cookies = {}
        self.base_roles = ()
        if base_setup is not None:
            builder = Harness("sqlite:///" + str(self.base_db), self.base_seed)
            try:
                base_setup(builder)
                self.base_seed = copy.deepcopy(builder.seed)
                self.base_roles = tuple(builder.clients)
                self.base_cookies = {r: _snapshot_cookies(c) for r, c in builder.clients.items()}
            finally:
                _close_harness(builder)
        _backup_sqlite(self.base_db, self.live_db)
        self.harness = PooledSqliteHarness("sqlite:///" + str(self.live_db), self.base_seed, self)
        self._entries = {}

    def prepare_test(self):
        self.harness._replace_app(self.base_db, self.base_seed, self.base_cookies)
        self.harness._pristine = True
        self.harness._unit_seed_base_ready = self.has_base_setup
        return self.harness

    def restore(self, key, builder, *, clock_context=None):
        entry = self._entries.get(key)
        if entry is None:
            seed_db = self.work_dir / f"scenario-{len(self._entries)}.db"
            _copy_scenario(self.base_db, seed_db)
            temp = Harness("sqlite:///" + str(seed_db), self.base_seed)
            try:
                if self.base_cookies:
                    for role, saved_cookies in self.base_cookies.items():
                        client = TestClient(temp.app, base_url=temp.settings.public_origin)
                        client.headers["origin"] = temp.settings.public_origin
                        _apply_cookies(client, saved_cookies)
                        temp.clients[role] = client
                with (clock_context() if clock_context is not None else _null_ctx()):
                    _reauthenticate_expired_roles(temp, self.base_roles)
                    result = builder(temp)
                cookies = {r: _snapshot_cookies(c) for r, c in temp.clients.items()}
                entry = _SqliteEntry(
                    db_path=seed_db,
                    result=copy.deepcopy(result),
                    seed=copy.deepcopy(temp.seed),
                    cookies=cookies,
                )
            finally:
                _close_harness(temp)
            self._entries[key] = entry
        self.harness._reset_to_entry(entry.db_path, entry.seed, entry.cookies)
        self.harness._pristine = False
        return copy.deepcopy(entry.result)

    def close(self):
        try:
            for client in list(self.harness._clients.values()):
                client.close()
            self.harness._clients.clear()
        finally:
            self.harness._app.state.engine.dispose()


class LazyPgHarness(Harness):
    """PostgreSQL Harness that defers CREATE DATABASE until first access or scenario template restore."""

    def __init__(self, pool, stack):
        self._pool = pool
        self._stack = stack
        self._pristine = True
        self._unit_seed_base_ready = pool.has_base_setup
        self._app = None
        self._settings = None
        self._clients = {}
        self._session_deadlines = {}
        self.seed = copy.deepcopy(pool.base_seed)

    def _materialize(self, db_name, seed, cookies):
        raw_url = self._stack.enter_context(
            postgres_database(self._pool.worker_url, "rota_test_" + uuid.uuid4().hex, db_name)
        )
        scoped_url = make_url(raw_url).update_query_dict(self._pool.query).render_as_string(hide_password=False)
        inner = Harness(scoped_url, seed)
        self._stack.callback(_close_harness, self)
        self._stack.callback(_close_harness, inner)
        self._app = inner.app
        self._settings = inner.settings
        self._clients = inner.clients
        self.seed = inner.seed
        _attach_cookies(self, cookies)
        _track_session_deadlines(self)
        self._pristine = False

    def _ensure_blank(self):
        if self._app is None:
            self._materialize(self._pool.base_db_name, self._pool.base_seed, self._pool.base_cookies)

    @property
    def app(self):
        self._ensure_blank()
        self._pristine = False
        return self._app

    @app.setter
    def app(self, value):
        self._ensure_blank()
        if self._app is not value:
            for client in self._clients.values():
                client.close()
            self._clients.clear()
            self._session_deadlines.clear()
        self._pristine = False
        self._app = value

    @property
    def settings(self):
        self._ensure_blank()
        return self._settings

    @settings.setter
    def settings(self, value):
        self._ensure_blank()
        self._pristine = False
        self._settings = value

    @property
    def clients(self):
        self._ensure_blank()
        return self._clients

    @clients.setter
    def clients(self, value):
        self._ensure_blank()
        self._pristine = False
        self._clients = value
        self._session_deadlines.clear()

    def client(self, role):
        self._ensure_blank()
        _refresh_expired_client(self, role)
        created = role not in self._clients
        self._pristine = False
        client = super().client(role)
        if created:
            self._session_deadlines[role] = _session_deadline(self._app.state.engine, client)
        return client

    def restore_scenario(self, key, builder, *, clock_context=None):
        entry = self._pool.ensure(key, builder, clock_context=clock_context)
        self._materialize(entry.db_name, entry.seed, entry.cookies)
        return copy.deepcopy(entry.result)


class PgTemplatePool:
    """Builds immutable PostgreSQL scenario templates once per module and drops all of them on teardown."""

    def __init__(self, worker_url, template_url, base_seed, *, base_setup=None):
        self.worker_url = worker_url
        parsed = make_url(template_url)
        self.query = parsed.query
        self.stack = ExitStack()
        self.has_base_setup = base_setup is not None
        self.base_seed = copy.deepcopy(base_seed)
        self.base_cookies = {}
        self.base_roles = ()
        self.base_db_name = parsed.database
        if base_setup is not None:
            try:
                base_name = "rota_template_" + uuid.uuid4().hex
                raw_url = self.stack.enter_context(postgres_database(worker_url, base_name, parsed.database))
                scoped_url = make_url(raw_url).update_query_dict(self.query).render_as_string(hide_password=False)
                builder = Harness(scoped_url, self.base_seed)
                try:
                    base_setup(builder)
                    self.base_seed = copy.deepcopy(builder.seed)
                    self.base_roles = tuple(builder.clients)
                    self.base_cookies = {r: _snapshot_cookies(c) for r, c in builder.clients.items()}
                finally:
                    _close_harness(builder)
                self.base_db_name = base_name
            except BaseException:
                self.stack.close()
                raise
        self._entries = {}

    def ensure(self, key, builder, *, clock_context=None):
        entry = self._entries.get(key)
        if entry is not None:
            return entry
        db_name = "rota_template_" + uuid.uuid4().hex
        raw_url = self.stack.enter_context(postgres_database(self.worker_url, db_name, self.base_db_name))
        scoped_url = make_url(raw_url).update_query_dict(self.query).render_as_string(hide_password=False)
        temp = Harness(scoped_url, self.base_seed)
        try:
            if self.base_cookies:
                for role, saved_cookies in self.base_cookies.items():
                    client = TestClient(temp.app, base_url=temp.settings.public_origin)
                    client.headers["origin"] = temp.settings.public_origin
                    _apply_cookies(client, saved_cookies)
                    temp.clients[role] = client
            with (clock_context() if clock_context is not None else _null_ctx()):
                _reauthenticate_expired_roles(temp, self.base_roles)
                result = builder(temp)
            cookies = {r: _snapshot_cookies(c) for r, c in temp.clients.items()}
            entry = _PgEntry(
                db_name=db_name,
                result=copy.deepcopy(result),
                seed=copy.deepcopy(temp.seed),
                cookies=cookies,
            )
        finally:
            _close_harness(temp)
        self._entries[key] = entry
        return entry

    @contextmanager
    def test_harness(self):
        with ExitStack() as stack:
            yield LazyPgHarness(self, stack)

    def close(self):
        self.stack.close()


@contextmanager
def _null_ctx():
    yield


def fast_workspace(h, name="Independent acceptance fixture", start="2026-10-04", end="2026-10-11", base=None):
    return h.command(
        "coordinator",
        "workspace.create",
        {"name": name, "starts_on": start, "ends_on": end, "base_publication_id": base},
        hydrate_validation=False,
    )["workspace"]


def synthetic_additions(h, count):
    return [{'shift_id': str(uuid.UUID(int=index + 1)),
             'participant': {'person_id': h.seed['people'][index % len(h.seed['people'])],
                             'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00',
                             'participation': 'staff', 'overtime': False}}
            for index in range(count)]


def fast_shift(h, w, start="2026-10-04T08:00:00+02:00", end="2026-10-04T12:00:00+02:00",
               people=None, service=0, location=0, typ=None, attributes=None):
    people = [h.seed["people"][0]] if people is None else people
    participants = [p if isinstance(p, dict) else {"person_id": p, "start": start, "end": end} for p in people]
    payload = {
        "workspace_id": w["id"],
        "assignment_type_id": typ or h.seed["type"],
        "location_id": h.seed["locations"][location],
        "service_ids": [h.seed["services"][service]],
        "start": start,
        "end": end,
        "participants": participants,
        "attributes": attributes or {},
        "override_reason": "Synthetic assignment for independent validation",
    }
    return h.command("coordinator", "shift.create", payload, revision=w["revision"], hydrate_validation=False)


def fast_lifecycle(h, w, action, role="coordinator", *, status=200):
    return h.command(
        role, f"workspace.{action}", {"reason": "Independent test review decision"},
        w["id"], w["revision"], status=status, hydrate_validation=False,
    )


def fast_publish(h, w):
    w = fast_lifecycle(h, w, "submit")["workspace"]
    w = fast_lifecycle(h, w, "approve", "approver")["workspace"]
    return fast_lifecycle(h, w, "publish")


def restore_scenario(h, key, builder, *, clock_context=None):
    """Restore a cached module scenario into a pristine pooled harness, or run builder(h) live."""
    if isinstance(h, PooledSqliteHarness) and h._pristine:
        return h._pool.restore(key, builder, clock_context=clock_context)
    if isinstance(h, LazyPgHarness) and h._pristine:
        return h.restore_scenario(key, builder, clock_context=clock_context)
    return builder(h)
