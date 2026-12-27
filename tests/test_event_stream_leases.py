"""Event stream admission and cleanup are shared by independent API engines."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from threading import Event
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import event, func, select
from starlette.requests import ClientDisconnect, Request

from apps.api import main, models as m, stream_leases
from apps.api.db import make_engine, transaction
from apps.worker.main import prune_security_state
from tests.clock_support import freeze_clock


@contextmanager
def independent_engine(h):
    engine = make_engine(h.settings.database_url, settings=h.settings)
    try:
        yield engine
    finally:
        engine.dispose()


def fill(engine, identity, count):
    leases = [stream_leases.acquire(engine, identity) for _ in range(count)]
    assert all(leases)
    return leases


def test_second_app_shares_cap_and_disconnect_frees_a_slot(h, monkeypatch):
    freeze_clock(monkeypatch)
    cookies = dict(h.client("coordinator").cookies)
    identity = h.seed["identities"]["coordinator"]
    fill(h.app.state.engine, identity, stream_leases.STREAMS_PER_IDENTITY - 1)

    async def scenario(second_app):
        opened, disconnected = asyncio.Event(), asyncio.Event()
        first_request = iter([{"type": "http.request", "body": b""}])

        async def receive():
            if message := next(first_request, None):
                return message
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if b"event: pulse" in message.get("body", b""):
                opened.set()

        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.0"}, "http_version": "1.1",
                 "method": "GET", "scheme": "http", "path": "/api/events", "raw_path": b"/api/events",
                 "query_string": b"", "root_path": "", "client": ("127.0.0.1", 1234), "server": ("localhost", 80),
                 "headers": [(b"host", b"localhost"),
                     (b"cookie", f"rota_session={cookies['rota_session']}".encode())]}
        running = asyncio.create_task(h.app(scope, receive, send))
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=second_app),
                                         base_url=h.settings.public_origin, cookies=cookies) as client:
                await asyncio.wait_for(opened.wait(), 10)
                blocked = await client.get("/api/events?once=true")
                assert blocked.status_code == 429
                assert blocked.json()["error"]["code"] == "TOO_MANY_STREAMS"
                assert blocked.json()["error"]["message"] == "Too many open pages for this sign-in; close some tabs and reload"

                disconnected.set()
                await asyncio.wait_for(running, 10)
                for _ in range(2):
                    accepted = await client.get("/api/events?once=true")
                    assert accepted.status_code == 200 and "event: pulse" in accepted.text
        finally:
            disconnected.set()
            await asyncio.wait_for(running, 10)

    with independent_engine(h) as engine:
        asyncio.run(scenario(main.create_app(h.settings, engine=engine)))


def test_renewal_keeps_live_slots_and_expiry_reclaims_only_the_abandoned_slot(h, monkeypatch):
    clock = m.now()
    freeze_clock(monkeypatch, lambda: clock)
    engine = h.app.state.engine
    identity = h.seed["identities"]["coordinator"]
    abandoned, *live = fill(engine, identity, stream_leases.STREAMS_PER_IDENTITY)

    clock += timedelta(seconds=stream_leases.PING_SECONDS)
    assert all(stream_leases.renew(engine, identity, lease_id) for lease_id in live)
    clock += stream_leases.LEASE_TTL - timedelta(seconds=stream_leases.PING_SECONDS)
    replacement, = fill(engine, identity, 1)
    assert stream_leases.acquire(engine, identity) is None
    assert not stream_leases.renew(engine, identity, abandoned)
    assert stream_leases.acquire(engine, h.seed["identities"]["staff"]) is not None

    with transaction(engine) as db:
        assert db.get(m.EventStreamLease, abandoned) is not None
    prune_security_state(engine)
    with transaction(engine) as db:
        assert set(db.scalars(select(m.EventStreamLease.id).where(m.EventStreamLease.identity_id == identity))) == {
            *live, replacement,
        }
    stream_leases.release(engine, abandoned)
    assert stream_leases.acquire(engine, identity) is None


def test_ping_renews_the_lease_and_response_start_failure_releases_it(h, monkeypatch):
    cookie = h.client("coordinator").cookies["rota_session"]
    endpoint = next(route.endpoint for route in h.app.routes if route.path == "/api/events")
    engine = h.app.state.engine
    clock = m.now()
    elapsed = 0.0
    freeze_clock(monkeypatch, lambda: clock)
    monkeypatch.setattr(main, "time", SimpleNamespace(monotonic=lambda: elapsed))

    async def elapse(*_):
        nonlocal clock, elapsed
        elapsed += stream_leases.PING_SECONDS + 1
        clock += timedelta(seconds=stream_leases.PING_SECONDS + 1)

    monkeypatch.setattr(main.live_updates, "wait", elapse)

    def expiry():
        with transaction(engine) as db:
            return db.scalar(select(m.EventStreamLease.expires_at))

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def fail_to_send(_message):
        raise OSError("Synthetic disconnected response")

    async def scenario():
        request = Request({"type": "http", "method": "GET", "path": "/api/events",
                           "headers": [(b"cookie", f"rota_session={cookie}".encode())]}, receive)
        response = await endpoint(request)
        body = response.body_iterator
        try:
            before = expiry()
            assert await anext(body) == ": connected\n\n"
            assert (await anext(body)).startswith("event: pulse\n")
            assert (await anext(body)).startswith("event: ping\n")
            assert expiry() - before == timedelta(seconds=stream_leases.PING_SECONDS + 1)
        finally:
            await body.aclose()
        assert expiry() is None

        unopened = await endpoint(request)
        assert expiry() is not None
        with pytest.raises(ClientDisconnect):
            await unopened({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, fail_to_send)
        assert expiry() is None

    asyncio.run(scenario())


@pytest.mark.postgres
def test_postgres_racing_engines_cannot_both_admit_the_last_slot(pg):
    engine = pg.app.state.engine
    identity = pg.seed["identities"]["coordinator"]
    fill(engine, identity, stream_leases.STREAMS_PER_IDENTITY - 1)
    inserted, contender_at_lock = Event(), Event()

    def hold_uncommitted_insert(_conn, _cursor, statement, *_):
        if statement.startswith("INSERT INTO event_stream_leases "):
            inserted.set()
            assert contender_at_lock.wait(10), "Second admission did not reach the identity lock"

    def observe_contender(_conn, cursor, statement, parameters, *_):
        if "pg_advisory_xact_lock(" in statement:
            try:
                assert inserted.is_set()
                cursor.execute(statement.replace("pg_advisory_xact_lock", "pg_try_advisory_xact_lock"), parameters)
                assert cursor.fetchone() == (False,)
            finally:
                contender_at_lock.set()

    with independent_engine(pg) as second, ThreadPoolExecutor(max_workers=2) as pool:
        event.listen(engine, "after_cursor_execute", hold_uncommitted_insert)
        event.listen(second, "before_cursor_execute", observe_contender)
        try:
            first = pool.submit(stream_leases.acquire, engine, identity)
            assert inserted.wait(10), "First admission did not reach its insert"
            contender = pool.submit(stream_leases.acquire, second, identity)
            assert first.result(timeout=10) is not None
            assert contender.result(timeout=10) is None
        finally:
            contender_at_lock.set()
            event.remove(engine, "after_cursor_execute", hold_uncommitted_insert)
            event.remove(second, "before_cursor_execute", observe_contender)

    with transaction(engine) as db:
        assert db.scalar(select(func.count()).select_from(m.EventStreamLease)) == stream_leases.STREAMS_PER_IDENTITY
