"""Restricted PostgreSQL logins, migration ownership and overlapping sign-in changes."""
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from queue import Queue
from time import monotonic

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from apps.api import auth, models as m
from apps.api.db import bind_organisation, make_engine, transaction
from apps.api.errors import Problem
from apps.api.services.accounts import end_sessions
from .test_accounts import anonymous
from .test_duty_relative_dates import migrator  # noqa: F401
from .test_platform_organisations import harbour, platform  # noqa: F401
from .test_postgres_roles import apply_grants, runtime  # noqa: F401
from .test_session_continuity import approved, move, session_id

pytestmark = pytest.mark.postgres
FUNCTIONS = ("rota_lock_continuation(text,text)", "rota_continue_session(text,text,text,text)",
             "rota_logout_target(text,text,text)")


def assert_privileges(h):
    for engine in (h.app.state.engine, h.worker_engine):
        with engine.connect() as db:
            for table in ("session_continuations", "session_logout_proofs"):
                assert not db.scalar(text("""SELECT has_table_privilege(current_user, :table,
                    'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')"""), {"table": table})
            for signature in FUNCTIONS:
                assert db.scalar(text("SELECT has_function_privilege(current_user, :signature, 'EXECUTE')"),
                                 {"signature": signature}) == (engine is h.app.state.engine)


@pytest.mark.postgres_fresh
def test_upgrade_under_restricted_owner_and_reprovisioning(pg, runtime, migrator, monkeypatch):
    migration = import_module("migrations.versions.0229_session_continuity")
    owner = pg.app.state.engine
    with owner.begin() as db:
        schema = db.scalar(text("SELECT current_schema()"))
        # Restore just the predecessor shape in this disposable clone, before reapplying the real upgrade.
        db.exec_driver_sql("DROP FUNCTION " + ", ".join(FUNCTIONS))
        db.exec_driver_sql("DROP TABLE session_logout_proofs, session_continuations")
        db.exec_driver_sql("ALTER TABLE sessions DROP COLUMN authentication_expires_at, DROP COLUMN context_changed")
    apply_grants(owner, schema, runtime.api_role, worker_role=runtime.worker_role)
    engine = make_engine(migrator)
    try:
        with engine.begin() as db:
            assert not db.scalar(text("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"))
            for role in ("PUBLIC", runtime.api_role, runtime.worker_role):
                db.exec_driver_sql(f"ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} GRANT ALL ON TABLES TO {role}")
                db.exec_driver_sql(f"ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} GRANT EXECUTE ON FUNCTIONS TO {role}")
            operations = Operations(MigrationContext.configure(db))
            execute = operations.execute
            monkeypatch.setattr(migration, "op", operations)
            monkeypatch.setattr(operations, "execute", lambda sql: execute(
                sql.replace("rota_app", runtime.api_role).replace("rota_worker", runtime.worker_role)))
            migration.upgrade()
            for table in ("session_continuations", "session_logout_proofs"):
                assert db.scalar(text("SELECT row_security_active(to_regclass(:table))"), {"table": table})
        assert_privileges(runtime)
        client = runtime.client("staff")
        pending = {"cookie": "rota_session=" + client.cookies["rota_session"],
                   "x-csrf-token": client.cookies["rota_csrf"], "x-session-id": session_id(client)}
        move(client, "/auth/refresh")
        apply_grants(owner, schema, runtime.api_role, worker_role=runtime.worker_role)
        assert_privileges(runtime)
        move(client, "/auth/refresh")
        assert anonymous(runtime).post("/auth/logout", headers=pending).status_code == 200
        assert client.head("/auth/session").status_code == 401
    finally:
        engine.dispose()


@pytest.mark.parametrize("platform", ["postgres"], indirect=True)
def test_cross_organisation_logout_does_not_expose_bindings(harbour):
    h, organisation, _ = harbour
    path = approved(harbour)
    client = h.client("operator")
    token, csrf, original = client.cookies["rota_session"], client.cookies["rota_csrf"], session_id(client)
    move(client, path)
    for engine in (h.app.state.engine, h.worker_engine):
        for tenant in (None, h.seed["organisation_id"], organisation):
            for column in (m.SessionContinuation.id, m.SessionLogoutProof.presented_session_id):
                with pytest.raises(DBAPIError) as denied, transaction(engine) as db:
                    if tenant:
                        bind_organisation(db, tenant)
                    db.scalar(select(column))
                assert denied.value.orig.sqlstate == "42501"
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, h.seed["organisation_id"])
        assert auth._logout_target(db, token, csrf, original) is None
    with transaction(h.app.state.engine, write=True) as db:
        assert db.scalar(text("SELECT rota_logout_target(:key, :csrf, :id)"),
                         {"key": auth.digest(token), "csrf": auth.digest(csrf), "id": original}) is None
    assert anonymous(h).post("/auth/logout", headers={
        "cookie": "rota_session=" + token, "x-csrf-token": csrf, "x-session-id": original}).status_code == 200
    assert client.head("/auth/session").status_code == 401


@pytest.mark.parametrize("first", ["recovery", "replacement"])
def test_recovery_and_replacement_serialize_before_scanning_sessions(runtime, first):
    engine, client = runtime.app.state.engine, runtime.client("staff")
    move(client, "/auth/refresh")
    token = client.cookies["rota_session"]
    with transaction(engine) as db:
        actor = auth.session_actor(db, token, client.cookies["rota_csrf"], runtime.settings)
    waiter = Queue()

    def perform(db, action):
        bind_organisation(db, actor.organisation_id)
        if action == "recovery":
            return end_sessions(db, actor.identity_id, correlation_id="recovery")
        return auth.replace_session(db, actor, actor.department_id, runtime.settings, presented_token=token)["session_id"]

    def compete():
        with transaction(engine, write=True, serialize=False) as db:
            waiter.put(db.scalar(text("SELECT pg_backend_pid()")))
            return perform(db, "replacement" if first == "recovery" else "recovery")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction(engine, write=True, serialize=False) as db:
            result = perform(db, first)
            waiting = pool.submit(compete)
            pid = waiter.get(timeout=10)
            deadline, blocked = monotonic() + 10, False
            while not blocked and not waiting.done() and monotonic() < deadline:
                blocked = db.scalar(text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": pid})
            assert blocked, "PostgreSQL did not report the first change blocking the second"
            assert db.scalar(text("""SELECT EXISTS (SELECT FROM pg_locks WHERE pid = :pid AND granted
                AND relation = 'identities'::regclass AND mode = 'RowShareLock')"""), {"pid": pid})
        if first == "recovery":
            assert result == 1
            with pytest.raises(Problem) as error:
                waiting.result(timeout=10)
            assert error.value.code == "SESSION_EXPIRED"
            target = actor.session_id
        else:
            assert waiting.result(timeout=10) == 1
            target = result
    with transaction(engine) as db:
        bind_organisation(db, actor.organisation_id)
        assert not db.scalar(select(m.Session.id).where(
            m.Session.identity_id == actor.identity_id, m.Session.revoked.is_(False)))
        event = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.action == "auth.session_revoke", m.AuditEvent.correlation_id == "recovery")).one()
        assert event.target_id == target and event.actor_id == actor.identity_id
