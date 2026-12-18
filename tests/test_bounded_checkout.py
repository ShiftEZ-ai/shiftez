"""A request deadline bounds every connection checkout: pool wait, connection startup and health check."""
from contextlib import ExitStack
from dataclasses import replace
import selectors
import socket
from threading import Event, Thread, Timer
from time import monotonic

import psycopg
import psycopg.types.string
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout

from apps.api import db as database
from apps.api.main import create_app
from apps.api.settings import Settings
from apps.api.services import planning, planning_preparation
from tests.test_be_wave4_draft_actions import command as move_command, pair

# Scheduling and teardown allowance on a shared runner; no limit below is widened to pass.
SLACK = 0.15


class Relay:
    """A TCP relay to PostgreSQL that can stop forwarding, as an unresponsive server or network does."""

    def __init__(self, host, port):
        self.upstream = (host, port)
        self.listener = socket.create_server(('127.0.0.1', 0))
        self.port = self.listener.getsockname()[1]
        self.forwarding, self.stopped = Event(), Event()
        self.forwarding.set()
        self.sockets = [self.listener]
        self.thread = Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        selector = selectors.DefaultSelector()
        selector.register(self.listener, selectors.EVENT_READ)
        pairs = {}
        while not self.stopped.is_set():
            if not self.forwarding.is_set():
                # Leave connections and unread bytes in the kernel; the client waits for a reply.
                self.forwarding.wait(0.05)
                continue
            for key, _ in selector.select(0.05):
                if key.fileobj is self.listener:
                    client, _ = self.listener.accept()
                    server = socket.create_connection(self.upstream)
                    self.sockets += [client, server]
                    pairs[client], pairs[server] = server, client
                    selector.register(client, selectors.EVENT_READ)
                    selector.register(server, selectors.EVENT_READ)
                    continue
                if key.fileobj not in pairs:
                    continue  # closed with its partner earlier in this batch of events
                try:
                    if data := key.fileobj.recv(65536):
                        pairs[key.fileobj].sendall(data)
                        continue
                except OSError:
                    pass
                # One end finished or failed: close the pair, and keep relaying the others.
                for end in (key.fileobj, pairs.pop(key.fileobj)):
                    pairs.pop(end, None)
                    selector.unregister(end)
                    end.close()
        selector.close()

    def close(self):
        self.stopped.set()
        self.forwarding.set()
        self.thread.join(5)
        assert not self.thread.is_alive(), 'The relay thread did not stop'
        for end in self.sockets:
            end.close()


def _small_pool(h, pool_timeout=5, **limits):
    settings = replace(h.settings, db_pool_size=1, db_max_overflow=0, db_pool_timeout_seconds=pool_timeout, **limits)
    return settings, database.make_engine(settings.database_url, settings=settings)


# Each case has one outcome: the request's deadline ends the wait first, or the pool's configured timeout does.
@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('budget, pool_timeout, refusal', [
    (0.3, 5, database.DatabaseWriteTimeout),
    (30, 1, PoolTimeout),
], ids=['deadline_first', 'pool_timeout_first'])
def test_checkout_waits_only_for_the_remaining_deadline(h, budget, pool_timeout, refusal):
    _, engine = _small_pool(h, pool_timeout)
    try:
        with engine.connect() as holder:
            holder.execute(text('SELECT 1'))
            started = monotonic()
            with pytest.raises(refusal) as refused:
                with database.transaction(engine, deadline=started + budget) as db:
                    db.execute(text('SELECT 1'))
            elapsed = monotonic() - started
            assert type(refused.value) is refusal
            assert engine.pool.checkedout() == 1
        ends = min(budget, pool_timeout)
        assert ends - SLACK <= elapsed <= ends + SLACK, elapsed
        # The pool is unchanged: the held connection returns and serves the next caller.
        with database.transaction(engine) as db:
            assert db.scalar(text('SELECT 1')) == 1
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_preview_checkout_after_a_check_uses_the_remaining_deadline(h, monkeypatch):
    workspace, source, target = pair(h)
    before = h.detail(workspace)
    signed_in = h.client('coordinator')
    budget = 2.0
    settings, engine = _small_pool(h, command_write_budget_ms=int(budget * 1000))
    evaluate = planning.evaluate
    saturated = []

    with ExitStack() as resources:
        resources.callback(engine.dispose)
        client = TestClient(create_app(settings, engine), base_url=settings.public_origin,
                            cookies=signed_in.cookies, headers=signed_in.headers)
        resources.callback(client.close)

        def fill_pool_after_check(*args, **kwargs):
            result = evaluate(*args, **kwargs)
            if not saturated:
                # The pass that raised this check has already returned its connection.
                assert engine.pool.checkedout() == 0
                resources.enter_context(engine.connect()).execute(text('SELECT 1'))
                saturated.append(monotonic())
            return result

        monkeypatch.setattr(planning, 'evaluate', fill_pool_after_check)
        started = monotonic()
        response = client.post('/api/planner/preview', json=move_command(workspace, source, target))
        elapsed = monotonic() - started

    assert saturated
    assert response.status_code == 503, response.text
    assert response.json()['error']['code'] == 'DATABASE_READ_TIMEOUT'
    # The whole request, including the next pass's checkout, stayed within its one budget.
    assert elapsed <= budget + SLACK, elapsed
    assert h.detail(workspace) == before


def test_no_check_computes_after_the_deadline(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(database, 'time', type('Clock', (), {'monotonic': staticmethod(lambda: clock[0])}))
    computed = []

    def first(_plan, replay):
        assert not replay
        clock[0] = 2.0  # the pass itself used up the request's budget
        raise planning_preparation.ComputePreparation('key', lambda: computed.append(True))

    with pytest.raises(database.DatabaseWriteTimeout):
        planning_preparation.prepare_then_replay('shift.action', first, deadline=1.0)
    assert computed == []


class Silent:
    """A server that accepts connections and never replies, as an unresponsive host does."""

    def __enter__(self):
        self.listener = socket.create_server(('127.0.0.1', 0))
        return self.listener.getsockname()[1]

    def __exit__(self, *_):
        self.listener.close()


def _silent_engine(port, connect_timeout):
    # make_engine passes the pool timeout to psycopg as its configured connect_timeout.
    settings = Settings(db_pool_size=1, db_max_overflow=0, db_pool_timeout_seconds=connect_timeout)
    return database.make_engine(f'postgresql+psycopg://rota@127.0.0.1:{port}/rota', settings=settings)


def test_a_connect_with_a_deadline_ends_at_the_deadline_first():
    with Silent() as port:
        engine = _silent_engine(port, connect_timeout=10)
        try:
            started = monotonic()
            with pytest.raises(database.DatabaseWriteTimeout):
                with database.transaction(engine, deadline=started + 0.3) as db:
                    db.execute(text('SELECT 1'))
            elapsed = monotonic() - started
            assert engine.pool.checkedout() == 0
        finally:
            engine.dispose()
    assert 0.3 - SLACK <= elapsed <= 0.3 + SLACK, elapsed


def test_a_connect_with_a_later_deadline_keeps_its_configured_timeout():
    with Silent() as port:
        engine = _silent_engine(port, connect_timeout=2)
        try:
            started = monotonic()
            with pytest.raises(OperationalError) as refused:
                with database.transaction(engine, deadline=started + 30) as db:
                    db.execute(text('SELECT 1'))
            elapsed = monotonic() - started
        finally:
            engine.dispose()
    # psycopg's own refusal at its own connect timeout, as without a deadline.
    assert type(refused.value.orig) is psycopg.errors.ConnectionTimeout, refused.value
    assert 2 - SLACK <= elapsed <= 2 + SLACK, elapsed


@pytest.mark.postgres
def test_a_connect_with_a_deadline_keeps_the_driver_options(pg):
    settings = replace(pg.settings, db_pool_size=1, db_max_overflow=0)
    values = []
    for deadline in (None, monotonic() + 30):
        engine = database.make_engine(settings.database_url, settings=settings)
        # SQLAlchemy passes its adapters to psycopg as the driver option `context`, never a libpq parameter. A loader
        # only that context has shows that each new connection uses it.
        engine.dialect._psycopg_adapters_map.register_loader('interval', psycopg.types.string.TextLoader)
        try:
            with database.transaction(engine, deadline=deadline) as db:
                raw = db.connection().connection.driver_connection
                assert isinstance(raw, database._deadline_connection()) is (deadline is not None)
                values.append(db.scalar(text("SELECT interval '1 day'")))
        finally:
            engine.dispose()
    assert values == ['1 day', '1 day']


def _relayed_engine(pg, relay_port):
    url = make_url(pg.settings.database_url)
    relayed = url.set(host='127.0.0.1', port=relay_port).render_as_string(hide_password=False)
    settings = replace(pg.settings, database_url=relayed, db_pool_size=1, db_max_overflow=0, db_pool_timeout_seconds=5)
    return database.make_engine(relayed, settings=settings)


@pytest.mark.postgres
@pytest.mark.parametrize('stall', ['startup', 'health_check'])
def test_a_stalled_connection_ends_at_the_deadline_and_leaves_the_pool_usable(pg, stall):
    url = make_url(pg.settings.database_url)
    relay = Relay(url.host or '127.0.0.1', url.port or 5432)
    engine = _relayed_engine(pg, relay.port)
    # Without a bound the stalled call would wait for the relay; resume it after five seconds so a regression
    # fails on the elapsed time below instead of hanging.
    safety = Timer(5, relay.forwarding.set)
    try:
        if stall == 'health_check':
            with database.transaction(engine, deadline=monotonic() + 30) as db:
                assert db.scalar(text('SELECT 1')) == 1
            assert engine.pool.checkedin() == 1  # a pooled connection that the next checkout pings
        relay.forwarding.clear()
        safety.start()
        started = monotonic()
        with pytest.raises(database.DatabaseWriteTimeout):
            with database.transaction(engine, deadline=started + 0.3) as db:
                db.execute(text('SELECT 1'))
        elapsed = monotonic() - started
        assert elapsed <= 0.3 + SLACK, elapsed
        # The stalled connection was closed and its slot returned, not lent again half-read.
        assert engine.pool.checkedout() == 0
        relay.forwarding.set()
        with database.transaction(engine, deadline=monotonic() + 30) as db:
            assert db.scalar(text('SELECT 1')) == 1
        assert engine.pool.checkedout() == 0
    finally:
        safety.cancel()
        engine.dispose()
        relay.close()
