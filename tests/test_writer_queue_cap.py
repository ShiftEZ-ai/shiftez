"""Waiting serialized writers are capped per process before DB checkout so reads and /health/ready stay served."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Event
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import TimeoutError as PoolTimeout

from apps.api import db as database
from apps.api.main import create_app
from apps.api.settings import Settings
from packages.contracts import schemas as s


def test_db_max_waiting_writers_setting_defaults_env_and_bounds(monkeypatch, tmp_path):
    defaults = Settings(environment="test")
    assert defaults.db_max_waiting_writers == 6
    assert defaults.db_max_waiting_writers < defaults.db_pool_size + defaults.db_max_overflow

    monkeypatch.setenv("ROTA_DB_MAX_WAITING_WRITERS", "4")
    configured = Settings.from_env()
    configured.check()
    assert configured.db_max_waiting_writers == 4

    for value in (1, 100):
        replace(Settings(environment="test"), db_max_waiting_writers=value).check()
    for value in (0, 101):
        with pytest.raises(RuntimeError, match="ROTA_DB_MAX_WAITING_WRITERS"):
            replace(Settings(environment="test"), db_max_waiting_writers=value).check()

    engine = database.make_engine("sqlite:///" + str(tmp_path / "writer-cap-env.db"))
    try:
        assert engine.get_execution_options()["rota_write_settings"].db_max_waiting_writers == 4
    finally:
        engine.dispose()


def test_database_writer_busy_contract_is_definite_503():
    assert s.DATABASE_WRITER_BUSY == "DATABASE_WRITER_BUSY"
    assert s.UNAVAILABLE_OUTCOME[s.DATABASE_WRITER_BUSY] == "definite"
    assert s.DATABASE_WRITER_BUSY in s.DATABASE_TIMEOUT_MESSAGES
    exc = database.DatabaseWriterBusy()
    assert exc.status == 503
    assert exc.code == s.DATABASE_WRITER_BUSY
    assert exc.details == {"retry_after": 1}


def test_excess_waiting_writers_fail_fast_without_checkout_while_reads_and_readiness_stay_served(h):
    # Pool capacity = 4 (size 2 + overflow 2); cap = 2 waiting writers -> at most 1 active + 2 waiting = 3 connections,
    # leaving at least 1 connection free for reads and /health/ready at all times.
    settings = replace(
        h.settings,
        db_pool_size=2,
        db_max_overflow=2,
        db_pool_timeout_seconds=1,
        db_max_waiting_writers=2,
        command_lock_timeout_ms=10_000,
        command_write_budget_ms=15_000,
    )
    engine = database.make_engine(settings.database_url, settings=settings)
    signed_in = h.client("coordinator")
    app = create_app(settings, engine)
    app.state.process_warmed = True

    active_acquired = Event()
    release_active = Event()
    waiters_blocking = Barrier(3)  # 2 waiting writers + main thread
    checkouts_during_rejection = []
    counting_rejections = Event()

    def count_checkout(_dbapi_conn, _record, _proxy):
        if counting_rejections.is_set():
            checkouts_during_rejection.append(1)

    def before_execute(_conn, _cursor, statement, *_args):
        if statement == "BEGIN IMMEDIATE" and active_acquired.is_set() and not release_active.is_set():
            waiters_blocking.wait(timeout=10)

    event.listen(engine.pool, "checkout", count_checkout)
    event.listen(engine, "before_cursor_execute", before_execute)

    def active_writer():
        with database.transaction(engine, write=True) as session:
            session.execute(text("SELECT 1"))
            active_acquired.set()
            assert release_active.wait(timeout=10)

    def waiting_writer():
        with database.transaction(engine, write=True) as session:
            return session.scalar(text("SELECT 1"))

    client = TestClient(app, base_url=settings.public_origin,
                        cookies=signed_in.cookies, headers=signed_in.headers)
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            active_future = pool.submit(active_writer)
            assert active_acquired.wait(timeout=10)

            waiter_futures = [pool.submit(waiting_writer) for _ in range(2)]
            waiters_blocking.wait(timeout=10)

            # Active writer (1) + waiting writers (2) = 3 checked-out connections out of 4.
            assert database._writer_queue(engine).counts() == (1, 2)
            assert engine.pool.checkedout() == 3

            # Additional writers fail fast BEFORE checking out a DB connection.
            counting_rejections.set()
            with pytest.raises(database.DatabaseWriterBusy) as direct_refusal:
                with database.transaction(engine, write=True):
                    pass
            assert direct_refusal.value.status == 503
            assert direct_refusal.value.code == s.DATABASE_WRITER_BUSY
            assert direct_refusal.value.details == {"retry_after": 1}

            with pytest.raises(database.DatabaseWriterBusy):
                database.retry_write(engine, lambda _db: None, attempts=3)

            # Deferring background callers receive DatabaseWriteDeferred without a DB checkout.
            with pytest.raises(database.DatabaseWriteDeferred):
                with database.transaction(engine.execution_options(rota_defer_busy_writer=True), write=True):
                    pass

            assert checkouts_during_rejection == []
            counting_rejections.clear()

            # HTTP command write returns 503 + Retry-After + definite error code.
            overflow = client.post(
                "/api/commands",
                headers={"idempotency-key": str(uuid.uuid4())},
                json={"kind": "notification.ack_all", "payload": {}},
            )
            assert overflow.status_code == 503, overflow.text
            assert overflow.headers.get("retry-after") == "1"
            assert overflow.json()["error"]["code"] == s.DATABASE_WRITER_BUSY
            assert overflow.json()["error"]["message"] == s.DATABASE_TIMEOUT_MESSAGES[s.DATABASE_WRITER_BUSY]

            # Concurrent read endpoints and /health/ready remain served using the reserved pool capacity.
            ready = client.get("/health/ready")
            assert ready.status_code == 200, ready.text
            assert ready.json()["status"] == "ready"
            me = client.get("/api/me")
            assert me.status_code == 200, me.text
            requests_all = client.get("/api/requests/all")
            assert requests_all.status_code == 200, requests_all.text

            # Release active writer: queued writers drain cleanly with zero leaked slots.
            release_active.set()
            active_future.result(timeout=10)
            assert [f.result(timeout=10) for f in waiter_futures] == [1, 1]

            assert database._writer_queue(engine).counts() == (0, 0)
            assert engine.pool.checkedout() == 0

            # Subsequent HTTP write succeeds cleanly.
            saved = client.post(
                "/api/commands",
                headers={"idempotency-key": str(uuid.uuid4())},
                json={"kind": "notification.ack_all", "payload": {}},
            )
            assert saved.status_code == 200, saved.text
    finally:
        release_active.set()
        client.close()
        event.remove(engine.pool, "checkout", count_checkout)
        event.remove(engine, "before_cursor_execute", before_execute)
        engine.dispose()


def test_writer_cap_enforces_pool_headroom_when_pool_is_smaller_than_configured_cap(h):
    # Pool capacity is 3 (size 3, overflow 0) while configured db_max_waiting_writers is default 6.
    # Runtime headroom cap must leave at least 1 connection free (so at most 1 active + 1 waiting = 2).
    settings = replace(
        h.settings,
        db_pool_size=3,
        db_max_overflow=0,
        db_pool_timeout_seconds=1,
        db_max_waiting_writers=6,
        command_lock_timeout_ms=10_000,
        command_write_budget_ms=15_000,
    )
    engine = database.make_engine(settings.database_url, settings=settings)
    app = create_app(settings, engine)
    app.state.process_warmed = True

    active_acquired = Event()
    release_active = Event()
    waiter_blocking = Event()

    def before_execute(_conn, _cursor, statement, *_args):
        if statement == "BEGIN IMMEDIATE" and active_acquired.is_set() and not release_active.is_set():
            waiter_blocking.set()

    event.listen(engine, "before_cursor_execute", before_execute)

    def active_writer():
        with database.transaction(engine, write=True) as session:
            session.execute(text("SELECT 1"))
            active_acquired.set()
            assert release_active.wait(timeout=10)

    def waiting_writer():
        with database.transaction(engine, write=True) as session:
            return session.scalar(text("SELECT 1"))

    client = TestClient(app, base_url=settings.public_origin)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            active_future = pool.submit(active_writer)
            assert active_acquired.wait(timeout=10)

            waiter_future = pool.submit(waiting_writer)
            assert waiter_blocking.wait(timeout=10)

            # 1 active + 1 waiting = 2 connections; 3rd writer is rejected so 1 connection stays free.
            assert database._writer_queue(engine).counts() == (1, 1)
            with pytest.raises(database.DatabaseWriterBusy):
                with database.transaction(engine, write=True):
                    pass

            ready = client.get("/health/ready")
            assert ready.status_code == 200, ready.text
            assert ready.json()["status"] == "ready"

            release_active.set()
            active_future.result(timeout=10)
            assert waiter_future.result(timeout=10) == 1
            assert database._writer_queue(engine).counts() == (0, 0)
    finally:
        release_active.set()
        client.close()
        event.remove(engine, "before_cursor_execute", before_execute)
        engine.dispose()


def test_writer_queue_releases_slots_on_errors_connect_failure_and_reentry(tmp_path, monkeypatch):
    settings = Settings(
        environment="test",
        database_url="sqlite:///" + str(tmp_path / "writer-leak.db"),
        db_pool_size=2,
        db_max_overflow=2,
        db_max_waiting_writers=1,
    )
    engine = database.make_engine(settings.database_url, settings=settings)
    try:
        # 1. Exception inside active transaction body releases slot cleanly.
        with pytest.raises(RuntimeError, match="boom"):
            with database.transaction(engine, write=True):
                assert database._writer_queue(engine).counts() == (1, 0)
                raise RuntimeError("boom")
        assert database._writer_queue(engine).counts() == (0, 0)

        # 2. Pool checkout failure before lock acquisition releases waiting slot cleanly.
        def fail_checkout():
            raise PoolTimeout("synthetic checkout failure")

        monkeypatch.setattr(engine.pool, "_do_get", fail_checkout)
        with pytest.raises(PoolTimeout):
            with database.transaction(engine, write=True):
                pass
        assert database._writer_queue(engine).counts() == (0, 0)
        monkeypatch.undo()

        # 3. Re-entrant serialized write on the same thread does not double-count or self-reject.
        # (Use an outer active write with a mock connect failure on the inner one to exercise re-entry
        # without deadlocking SQLite on the same connection lock.)
        with database.transaction(engine, write=True) as outer:
            outer.execute(text("SELECT 1"))
            assert database._writer_queue(engine).counts() == (1, 0)
            with monkeypatch.context() as patch:
                patch.setattr(engine.pool, "_do_get", fail_checkout)
                with pytest.raises(PoolTimeout):
                    with database.transaction(engine, write=True):
                        pass
            assert database._writer_queue(engine).counts() == (1, 0)
        assert database._writer_queue(engine).counts() == (0, 0)

        # 4. Active writer raises while a waiting writer is queued: waiter takes over cleanly, zero leaked slots.
        active_entered = Event()
        release_active = Event()
        waiter_queued = Event()

        def before_execute(_conn, _cursor, statement, *_args):
            if statement == "BEGIN IMMEDIATE" and active_entered.is_set() and not release_active.is_set():
                waiter_queued.set()

        event.listen(engine, "before_cursor_execute", before_execute)
        try:
            def failing_active():
                with database.transaction(engine, write=True) as session:
                    session.execute(text("SELECT 1"))
                    active_entered.set()
                    assert release_active.wait(timeout=10)
                    raise RuntimeError("active failed")

            def queued_waiter():
                with database.transaction(engine, write=True) as session:
                    return session.scalar(text("SELECT 1"))

            with ThreadPoolExecutor(max_workers=2) as pool:
                active_future = pool.submit(failing_active)
                assert active_entered.wait(timeout=10)
                waiter_future = pool.submit(queued_waiter)
                assert waiter_queued.wait(timeout=10)
                assert database._writer_queue(engine).counts() == (1, 1)
                with pytest.raises(database.DatabaseWriterBusy):
                    with database.transaction(engine, write=True):
                        pass
                release_active.set()
                with pytest.raises(RuntimeError, match="active failed"):
                    active_future.result(timeout=10)
                assert waiter_future.result(timeout=10) == 1
        finally:
            release_active.set()
            event.remove(engine, "before_cursor_execute", before_execute)
        assert database._writer_queue(engine).counts() == (0, 0)

        # 5. Subsequent normal write succeeds.
        with database.transaction(engine, write=True) as session:
            assert session.scalar(text("SELECT 1")) == 1
        assert database._writer_queue(engine).counts() == (0, 0)
    finally:
        engine.dispose()


@pytest.mark.postgres
def test_postgres_writer_cap_keeps_reads_readiness_and_liveness_writes_unstarved(pg, monkeypatch):
    settings = replace(
        pg.settings,
        db_pool_size=2,
        db_max_overflow=2,
        db_pool_timeout_seconds=1,
        db_max_waiting_writers=2,
        command_lock_timeout_ms=10_000,
        command_write_budget_ms=15_000,
    )
    engine = database.make_engine(settings.database_url, settings=settings)
    monkeypatch.setattr(database, "WRITE_LOCK_KEY", 1_000_000_000 + uuid.uuid4().int % 1_000_000_000)
    signed_in = pg.client("coordinator")
    app = create_app(settings, engine)
    app.state.process_warmed = True

    waiters_blocking = Barrier(3)  # 2 waiting writers + main thread
    checkouts_during_rejection = []
    counting_rejections = Event()

    def count_checkout(_dbapi_conn, _record, _proxy):
        if counting_rejections.is_set():
            checkouts_during_rejection.append(1)

    def before_execute(_conn, _cursor, statement, *_args):
        if statement.startswith("SELECT pg_advisory_xact_lock("):
            waiters_blocking.wait(timeout=10)

    event.listen(engine.pool, "checkout", count_checkout)
    event.listen(engine, "before_cursor_execute", before_execute)

    def waiting_writer():
        with database.transaction(engine, write=True) as session:
            return session.scalar(text("SELECT 1"))

    client = TestClient(app, base_url=settings.public_origin,
                        cookies=signed_in.cookies, headers=signed_in.headers)
    try:
        # External holder (simulating another process such as worker) holds the advisory write lock.
        with pg.app.state.engine.begin() as holder:
            holder.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": database.WRITE_LOCK_KEY})
            with ThreadPoolExecutor(max_workers=2) as pool:
                waiter_futures = [pool.submit(waiting_writer) for _ in range(2)]
                waiters_blocking.wait(timeout=10)

                assert database._writer_queue(engine).counts() == (0, 2)
                assert engine.pool.checkedout() == 2

                # Additional serialized writer fails fast with ZERO pool checkout.
                counting_rejections.set()
                with pytest.raises(database.DatabaseWriterBusy):
                    with database.transaction(engine, write=True):
                        pass
                assert checkouts_during_rejection == []
                counting_rejections.clear()

                # HTTP command fails fast with 503 + Retry-After.
                overflow = client.post(
                    "/api/commands",
                    headers={"idempotency-key": str(uuid.uuid4())},
                    json={"kind": "notification.ack_all", "payload": {}},
                )
                assert overflow.status_code == 503, overflow.text
                assert overflow.headers.get("retry-after") == "1"
                assert overflow.json()["error"]["code"] == s.DATABASE_WRITER_BUSY

                # Liveness writes (serialize=False) are NOT blocked by the serialized writer cap on PostgreSQL.
                assert database.liveness_write(engine, lambda db: db.scalar(text("SELECT 1"))) == 1

                # Reads and /health/ready continue to be served promptly.
                assert client.get("/health/ready").status_code == 200
                assert client.get("/api/me").status_code == 200

                # Releasing the external holder lets queued writers finish cleanly.
                holder.rollback()
                assert [f.result(timeout=10) for f in waiter_futures] == [1, 1]
                assert database._writer_queue(engine).counts() == (0, 0)
    finally:
        client.close()
        event.remove(engine.pool, "checkout", count_checkout)
        event.remove(engine, "before_cursor_execute", before_execute)
        engine.dispose()
