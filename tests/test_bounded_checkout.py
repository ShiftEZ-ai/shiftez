"""A request deadline bounds every connection checkout: pool wait, connection startup and health check."""
from contextlib import ExitStack, contextmanager
from contextvars import copy_context
from dataclasses import replace
import inspect
import logging
import os
import selectors
import socket
import sqlite3
import struct
from threading import Event, Thread, Timer, current_thread
import time
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4
import warnings

import psycopg
import psycopg.types.string
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout
from sqlalchemy.orm import Session

from apps.api import db as database
from apps.api.main import create_app
from packages.contracts import schemas as s
from apps.api.settings import Settings
from apps.api.services import planning, planning_preparation
from tests.test_be_wave4_draft_actions import command as move_command, pair

# These tests compare events, not durations: a request must end with its time over (_time_ran_out) and with whatever
# stalled it still in place. Each test ends its own stall once the request has answered; this long after it began the
# stall ends by itself, so a wait past the deadline fails instead of hanging.
HOLD_SECONDS = 5


def _time_ran_out(deadline):
    """Whether the request's time is over. One that is refused before that gave up early; one that is served or
    refused for another reason must still have time left. Limits are cut down to whole milliseconds, so one can fire
    slightly before the deadline."""
    try:
        database._remaining(deadline - 0.02)
    except database.DatabaseWriteTimeout:
        return True
    return False


@contextmanager
def _held(release, seconds=HOLD_SECONDS):
    """Keep something held during the block: ``release`` runs only if the block outlasts ``seconds``. Yields an event
    that is set just before that, so whoever waited for the release finds it set."""
    over = Event()

    def end():
        over.set()
        release()

    timer = Timer(seconds, end)
    timer.start()
    try:
        yield over
    finally:
        timer.cancel()
        timer.join()


def _connect_limits(monkeypatch, first_attempt=lambda: None):
    """The time limit each connection attempt waits under, in order. ``first_attempt`` runs as the first one starts,
    before its limit is taken."""
    from psycopg import waiting
    wait_conn, limits, attempts = waiting.wait_conn, [], []

    def remember(gen, interval=0.0, timeout=0.0):
        # psycopg waits on the attempt with its configured limit; the attempt's own wait, inside that, has the
        # shorter of that limit and the deadline (_connect_gen).
        if attempts:
            limits.append(timeout)
        elif not limits:
            first_attempt()
        attempts.append(gen)
        try:
            return wait_conn(gen, interval=interval, timeout=timeout)
        finally:
            attempts.pop()

    monkeypatch.setattr(waiting, 'wait_conn', remember)
    return limits


class Relay:
    """A TCP relay to PostgreSQL that can stop forwarding, as an unresponsive server or network does, or lose one
    reply: with ``lose_next_reply`` set, the server's next reply is withheld and its client's connection reset."""

    def __init__(self, host, port):
        self.upstream = (host, port)
        self.listener = socket.create_server(('127.0.0.1', 0))
        self.port = self.listener.getsockname()[1]
        self.forwarding, self.stopped, self.lose_next_reply, self.reply_lost = Event(), Event(), Event(), Event()
        self.forwarding.set()
        self.sockets = [self.listener]
        self.thread = Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        selector = selectors.DefaultSelector()
        selector.register(self.listener, selectors.EVENT_READ)
        pairs, servers = {}, set()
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
                    servers.add(server)
                    selector.register(client, selectors.EVENT_READ)
                    selector.register(server, selectors.EVENT_READ)
                    continue
                if key.fileobj not in pairs:
                    continue  # closed with its partner earlier in this batch of events
                if key.fileobj in servers and self.lose_next_reply.is_set():
                    # The server answered (here: COMMIT, applied); the client never hears it. Its connection is
                    # reset instead, as a failed network or proxy does.
                    self.lose_next_reply.clear()
                    # Set before the reset reaches the client, so a client that saw it never finds this unset.
                    self.reply_lost.set()
                    client = pairs[key.fileobj]
                    client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
                    for end in (key.fileobj, client):
                        pairs.pop(end, None)
                        selector.unregister(end)
                        end.close()
                    continue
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


class _Clock:
    """The database module's clock, moved forward by the test instead of waiting; every other function is real.

    ``hold`` stops it and ``run`` lets it go on from there in real time: a request whose budget must end in one wait
    then spends none of it before that wait, however slow the machine is. Where that wait follows a connect or replies
    whose own limits run in real time, the request starts with 30 s and ``offset`` takes all but the short budget away
    at the wait."""

    def __init__(self):
        self.offset, self._now = 0.0, monotonic

    def monotonic(self):
        return self._now() + self.offset

    def hold(self):
        moment = self._now()
        self._now = lambda: moment

    def run(self):
        behind = self._now() - monotonic()
        self._now = lambda: monotonic() + behind

    def __getattr__(self, name):
        return getattr(time, name)


def _controlled_clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(database, 'time', clock)
    return clock


def _executed(engine):
    """Every statement the database actually ran, in order, until the returned stop is called."""
    statements = []

    def remember(_connection, _cursor, statement, *_):
        statements.append(statement)

    event.listen(engine, 'after_cursor_execute', remember)
    return statements, lambda: event.remove(engine, 'after_cursor_execute', remember)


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
            deadline = monotonic() + budget
            # Returned to the pool before the longer of the two limits, so waiting for that one checks it out.
            with _held(holder.close, seconds=3) as over:
                with pytest.raises(refusal) as refused:
                    with database.transaction(engine, deadline=deadline) as db:
                        db.execute(text('SELECT 1'))
            assert type(refused.value) is refusal
            assert _time_ran_out(deadline) is (refusal is database.DatabaseWriteTimeout)
            assert not over.is_set() and engine.pool.checkedout() == 1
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
    settings, engine = _small_pool(h, command_write_budget_ms=2000)
    evaluate = planning.evaluate
    write_deadline, requested, saturated = planning_preparation.write_deadline, [], []
    clock = _controlled_clock(monkeypatch)

    def remember_deadline(engine):
        requested.append(write_deadline(engine))
        return requested[-1]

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
                holder = resources.enter_context(engine.connect())
                holder.execute(text('SELECT 1'))
                # Returned before the pool's own five seconds end, so only the request's deadline ends the wait first.
                saturated.append(resources.enter_context(_held(holder.close, seconds=4)))
                clock.run()
            return result

        clock.hold()  # the first pass and its check spend nothing: the whole budget is left for the full pool
        monkeypatch.setattr(planning, 'evaluate', fill_pool_after_check)
        monkeypatch.setattr(planning_preparation, 'write_deadline', remember_deadline)
        response = client.post('/api/planner/preview', json=move_command(workspace, source, target))
        # The whole request, including the next pass's checkout, had one budget, and ended with it while the pool was
        # still full.
        deadline, = requested
        assert _time_ran_out(deadline)
        over, = saturated
        assert not over.is_set() and engine.pool.checkedout() == 1

    assert response.status_code == 503, response.text
    assert response.json()['error']['code'] == 'DATABASE_READ_TIMEOUT'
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


def test_a_connect_with_a_deadline_ends_at_the_deadline_first(monkeypatch):
    clock = _controlled_clock(monkeypatch)

    def spend_the_budget_here():
        clock.offset += 29.7  # 0.3 s are left for the attempt itself
        clock.run()

    limits = _connect_limits(monkeypatch, spend_the_budget_here)
    with Silent() as port:
        engine = _silent_engine(port, connect_timeout=10)
        try:
            clock.hold()
            deadline = clock.monotonic() + 30
            # Not psycopg's own refusal, which its configured ten seconds would end in.
            with pytest.raises(database.DatabaseWriteTimeout):
                with database.transaction(engine, deadline=deadline) as db:
                    db.execute(text('SELECT 1'))
            assert _time_ran_out(deadline)
            assert engine.pool.checkedout() == 0
        finally:
            engine.dispose()
    limit, = limits
    assert 0 < limit <= 0.3, limit


def test_a_connect_with_a_later_deadline_keeps_its_configured_timeout(monkeypatch):
    limits = _connect_limits(monkeypatch)
    with Silent() as port:
        engine = _silent_engine(port, connect_timeout=2)
        try:
            deadline = monotonic() + 30
            with pytest.raises(OperationalError) as refused:
                with database.transaction(engine, deadline=deadline) as db:
                    db.execute(text('SELECT 1'))
            assert not _time_ran_out(deadline)
        finally:
            engine.dispose()
    # psycopg's own refusal at its own connect timeout, as without a deadline.
    assert type(refused.value.orig) is psycopg.errors.ConnectionTimeout, refused.value
    assert limits == [2]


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
                # One connection class, so a later checkout can bound its health check; without a deadline it
                # connects as psycopg does.
                assert isinstance(raw, database._deadline_connection())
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
    # Without a bound the stalled call would wait for the relay to resume.
    safety = Timer(HOLD_SECONDS, relay.forwarding.set)
    try:
        if stall == 'health_check':
            with database.transaction(engine, deadline=monotonic() + 30) as db:
                assert db.scalar(text('SELECT 1')) == 1
            assert engine.pool.checkedin() == 1  # a pooled connection that the next checkout pings
        relay.forwarding.clear()
        safety.start()
        deadline = monotonic() + 0.3
        with pytest.raises(database.DatabaseWriteTimeout):
            with database.transaction(engine, deadline=deadline) as db:
                db.execute(text('SELECT 1'))
        assert _time_ran_out(deadline) and not relay.forwarding.is_set()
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


def test_the_private_driver_and_pool_hooks_keep_their_shape():
    # The bounded checkout relies on these; an upgrade that changes them must fail here, not in a request.
    from psycopg import errors, waiting
    from psycopg.connection import _WAIT_INTERVAL
    from sqlalchemy.pool import QueuePool
    from sqlalchemy.util.queue import Queue

    assert issubclass(errors._WaitTimeout, Exception) and _WAIT_INTERVAL > 0
    assert list(inspect.signature(psycopg.Connection._connect_gen).parameters) == ['conninfo']
    assert list(inspect.signature(psycopg.Connection.wait).parameters) == ['self', 'gen', 'interval', 'timeout']
    assert list(inspect.signature(waiting.wait_conn).parameters)[:3] == ['gen', 'interval', 'timeout']
    assert QueuePool._queue_class is not None
    assert list(inspect.signature(Queue.get).parameters) == ['self', 'block', 'timeout']


CONNECT_ENVIRONMENT = ('PGSERVICE', 'PGSERVICEFILE', 'PGHOST', 'PGHOSTADDR', 'PGPORT', 'PGSSLMODE', 'PGDATABASE')


@pytest.mark.parametrize('conninfo, environment', [
    ('host=a.rota.test port=5001 dbname=rota sslmode=verify-full', {}),
    ('service=synthetic', {}),
    ('service=synthetic host=a.rota.test port=5001', {}),
    ('dbname=rota', {'PGSERVICE': 'synthetic'}),
    ('dbname=rota', {'PGSERVICE': 'synthetic', 'PGHOST': 'b.rota.test'}),
    ('host=a.rota.test,b.rota.test port=5001,5002', {'PGSSLMODE': 'require'}),
], ids=['explicit_tls', 'service', 'service_with_explicit_host', 'service_from_env', 'service_and_host_from_env',
        'hosts_with_tls_from_env'])
def test_a_bounded_connect_hands_psycopg_exactly_what_an_unbounded_one_does(monkeypatch, conninfo, environment):
    for name in CONNECT_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    calls = []

    class Refused(Exception):
        pass

    def connect(cls, conninfo='', **kwargs):
        calls.append((conninfo, kwargs, current_thread().name, database._checkout_deadline.get()))
        raise Refused()

    # psycopg's own connect, which looks hosts up and hands libpq the parameters, service and environment.
    monkeypatch.setattr(psycopg.Connection, 'connect', classmethod(connect))
    connection_class = database._deadline_connection()
    options = {'context': object(), 'connect_timeout': 2}
    with pytest.raises(Refused):
        connection_class.connect(conninfo, **options)
    deadline = monotonic() + 30
    scope = database._checkout_deadline.set(deadline)
    try:
        with pytest.raises(Refused):
            connection_class.connect(conninfo, **options)
    finally:
        database._checkout_deadline.reset(scope)
    unbounded, bounded = calls
    # The same parameters and driver options, untouched, so libpq applies explicit values, a service and the PG*
    # environment in its own order, and the same TLS settings, with a deadline or without. Only the thread differs.
    assert bounded[:2] == unbounded[:2] == (conninfo, options)
    assert unbounded[2:] == (current_thread().name, None)
    assert bounded[2:] == ('rota-db-connect', deadline)


@pytest.mark.postgres
@pytest.mark.parametrize('source', ['service', 'explicit_port_over_service', 'service_from_env'])
def test_a_service_connects_alike_with_and_without_a_deadline(pg, monkeypatch, tmp_path, source):
    url = make_url(pg.settings.database_url)
    for name in CONNECT_ENVIRONMENT + ('PGUSER', 'PGPASSWORD'):
        monkeypatch.delenv(name, raising=False)
    observed = []
    with Silent() as silent_port:
        # The service names the server. In the explicit case its port is a silent one, which an explicit port
        # overrides as libpq orders them; taken from the service, the connect would wait on a server that never
        # answers.
        lines = ['[rota_test]', f'host={url.host or "127.0.0.1"}', f'dbname={url.database}', f'user={url.username}',
                 f'port={silent_port if source == "explicit_port_over_service" else url.port or 5432}']
        if url.password:
            lines.append(f'password={url.password}')
        (tmp_path / 'pg_service.conf').write_text('\n'.join(lines) + '\n')
        monkeypatch.setenv('PGSERVICEFILE', str(tmp_path / 'pg_service.conf'))
        query = {}
        if source == 'service_from_env':
            monkeypatch.setenv('PGSERVICE', 'rota_test')
        else:
            query['service'] = 'rota_test'
        if source == 'explicit_port_over_service':
            query['port'] = str(url.port or 5432)
        rendered = make_url('postgresql+psycopg://').update_query_dict(query).render_as_string(hide_password=False)
        settings = replace(pg.settings, database_url=rendered, db_pool_size=1, db_max_overflow=0,
                           db_pool_timeout_seconds=2)
        for deadline in (None, monotonic() + 30):
            engine = database.make_engine(rendered, settings=settings)
            try:
                with database.transaction(engine, deadline=deadline) as db:
                    raw = db.connection().connection.driver_connection
                    observed.append((raw.info.host, raw.info.port, raw.info.dbname, raw.pgconn.ssl_in_use,
                                     db.scalar(text('SELECT 1'))))
            finally:
                engine.dispose()
    # The same server, database and TLS state either way, from the service and in libpq's order.
    unbounded, bounded = observed
    assert bounded == unbounded, observed
    assert unbounded[1:3] == (url.port or 5432, url.database) and unbounded[4] == 1, unbounded


@pytest.mark.postgres
def test_cold_warm_and_replacement_checkouts_connect_alike_within_the_deadline(pg, monkeypatch):
    settings = replace(pg.settings, db_pool_size=1, db_max_overflow=0)
    engine = database.make_engine(settings.database_url, settings=settings)
    connects, connect_within = [], database._connect_within

    def counted(connect, deadline, **options):
        connects.append(deadline)
        return connect_within(connect, deadline, **options)

    monkeypatch.setattr(database, '_connect_within', counted)
    seen = []
    try:
        for step in ('cold', 'warm', 'replacement'):
            deadline = monotonic() + 30
            with database.transaction(engine, deadline=deadline) as db:
                raw = db.connection().connection.driver_connection
                seen.append((raw, (raw.info.host, raw.info.port, raw.info.dbname, raw.pgconn.ssl_in_use), deadline))
                assert db.scalar(text('SELECT 1')) == 1
            if step == 'warm':
                raw.close()  # the next checkout's health check fails and the pool connects a replacement
    finally:
        engine.dispose()
    (cold, cold_state, cold_deadline), (warm, warm_state, _), (replacement, replacement_state, replaced_at) = seen
    # The pooled connection was lent again without connecting; the replacement connected as the first one did.
    assert warm is cold and replacement is not cold
    assert cold_state == warm_state == replacement_state, seen
    assert connects == [cold_deadline, replaced_at]


def _test_names(monkeypatch, addresses, stall=None):
    """Resolve `*.rota.test` names to ``addresses`` (none: unknown), after ``stall``; other names resolve as usual.
    Returns each test lookup's name and the thread that made it, as it starts."""
    real, lookups = socket.getaddrinfo, []

    def getaddrinfo(host, port, *args, **kwargs):
        if not str(host).endswith('.rota.test'):
            return real(host, port, *args, **kwargs)
        lookups.append((host, current_thread()))
        if stall is not None:
            stall()
        if host not in addresses:
            raise socket.gaierror(socket.EAI_NONAME, 'Name or service not known')
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', (address, int(port)))
                for address in addresses[host]]

    for name in CONNECT_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(socket, 'getaddrinfo', getaddrinfo)
    return lookups


@pytest.mark.parametrize('bounded', [False, True], ids=['no_deadline', 'deadline'])
def test_a_host_that_does_not_resolve_fails_as_in_psycopg(monkeypatch, bounded):
    lookups = _test_names(monkeypatch, {})
    engine = database.make_engine('postgresql+psycopg://rota@unknown.rota.test:5432/rota',
                                  settings=Settings(db_pool_size=1, db_max_overflow=0))
    try:
        with pytest.raises(OperationalError, match="failed to resolve host 'unknown.rota.test'"):
            with database.transaction(engine, deadline=monotonic() + 30 if bounded else None) as db:
                db.execute(text('SELECT 1'))
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()
    # psycopg looks the name up itself either way; with a deadline, in a connect thread.
    (name, thread), = lookups
    assert name == 'unknown.rota.test'
    assert thread.name.startswith('rota-db-connect') is bounded, thread


def test_a_stalled_host_lookup_ends_at_the_deadline_and_finishes_on_its_own(monkeypatch):
    release, finished = Event(), Event()

    def stall():
        release.wait(HOLD_SECONDS)
        finished.set()

    lookups = _test_names(monkeypatch, {}, stall=stall)
    engine = database.make_engine('postgresql+psycopg://rota@stalled.rota.test:5432/rota',
                                  settings=Settings(db_pool_size=1, db_max_overflow=0, db_pool_timeout_seconds=10))
    try:
        deadline = monotonic() + 0.3
        with pytest.raises(database.DatabaseWriteTimeout):
            with database.transaction(engine, deadline=deadline) as db:
                db.execute(text('SELECT 1'))
        assert _time_ran_out(deadline) and not finished.is_set()
        assert engine.pool.checkedout() == 0
    finally:
        release.set()
        engine.dispose()
    # One lookup, off the request's thread, which ends once the resolver answers; nothing retries it. It runs in a
    # daemon thread, so process exit never waits for it, and its slot is free again once it ends.
    (name, thread), = lookups
    assert (name, thread.name.startswith('rota-db-connect'), thread.daemon) == ('stalled.rota.test', True, True)
    assert finished.wait(5)
    thread.join(5)
    assert _free_connect_slots() == CONNECT_SLOTS


# The connect slot count (apps.api.db._CONNECT_SLOTS), spelled out so a connector without slots fails on behaviour.
CONNECT_SLOTS = 4


def _free_connect_slots():
    """How many connect slots are free now (each taken without waiting, then given back)."""
    slots, free = database._connect_slots, 0
    while slots.acquire(blocking=False):
        free += 1
    for _ in range(free):
        slots.release()
    return free


class _LateConnection:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def _saturate_the_connector():
    """Hold every connect slot with a connect that does not finish until the returned release is set. Returns the
    release, the connections the held connects make once released, and the threads that wait for them."""
    release, all_held, held, made = Event(), Event(), [], []

    def stalled_connect():
        held.append(True)
        if len(held) == CONNECT_SLOTS:
            all_held.set()
        release.wait(HOLD_SECONDS)
        made.append(_LateConnection())
        return made[-1]

    deadline = monotonic() + 30
    holders = [Thread(target=lambda: database._connect_within(stalled_connect, deadline), daemon=True)
               for _ in range(CONNECT_SLOTS)]
    for holder in holders:
        holder.start()
    assert all_held.wait(5), 'The connects never started'
    return release, made, holders


def test_a_saturated_connector_refuses_at_the_deadline_and_queues_nothing():
    release, made, holders = _saturate_the_connector()
    started_late = []
    try:
        deadline = monotonic() + 0.3
        with pytest.raises(database.DatabaseWriteTimeout):
            database._connect_within(lambda: started_late.append(True), deadline)
        assert _time_ran_out(deadline) and made == []  # every slot was still held
    finally:
        release.set()
        for holder in holders:
            holder.join(5)
    # The refused connect was never queued, so it never ran, even once slots came free; every slot is free again,
    # and the held connects, answered in time, were handed back rather than closed.
    assert started_late == [] and len(made) == CONNECT_SLOTS and not any(c.closed for c in made)
    assert database._CONNECT_SLOTS == CONNECT_SLOTS and _free_connect_slots() == CONNECT_SLOTS


@pytest.mark.parametrize('conninfo, environment, slot', [
    ('host=192.0.2.9 port=5001 sslmode=verify-full', {}, False),
    ('host=192.0.2.9,/run/postgresql, port=5001,5002,5003', {}, False),
    ('host=a.rota.test hostaddr=192.0.2.7', {}, False),
    ('dbname=rota', {'PGHOST': '2001:db8::1'}, False),
    ('dbname=rota', {}, False),
    ('host=a.rota.test', {}, True),
    ('host=192.0.2.9,a.rota.test port=5001,5002', {}, True),
    ('dbname=rota', {'PGHOST': 'a.rota.test'}, True),
    ('host=192.0.2.9 service=synthetic', {}, True),
    ('host=192.0.2.9', {'PGSERVICE': 'synthetic'}, True),
], ids=['address_with_tls', 'address_socket_and_default', 'hostaddr', 'address_from_env', 'default_host', 'name',
        'address_then_name', 'name_from_env', 'service', 'service_from_env'])
def test_only_a_connect_that_may_look_a_name_up_waits_for_a_connect_slot(monkeypatch, conninfo, environment, slot):
    for name in CONNECT_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    calls = []

    def connect(cls, conninfo='', **kwargs):
        calls.append((conninfo, kwargs, current_thread().name))
        return 'connected'

    # psycopg's own connect, which looks hosts up and hands libpq the parameters, service and environment.
    monkeypatch.setattr(psycopg.Connection, 'connect', classmethod(connect))
    connection_class = database._deadline_connection()
    options = {'context': object(), 'connect_timeout': 2}
    release, made, holders = _saturate_the_connector()
    try:
        # A connect that needs no slot has time to outlast the held ones, so waiting for a slot would show below.
        deadline = monotonic() + (0.3 if slot else 30)
        scope = database._checkout_deadline.set(deadline)
        try:
            if slot:
                with pytest.raises(database.DatabaseWriteTimeout):
                    connection_class.connect(conninfo, **options)
                assert _time_ran_out(deadline)
            else:
                assert connection_class.connect(conninfo, **options) == 'connected'
        finally:
            database._checkout_deadline.reset(scope)
        assert made == []  # answered while every slot was still held
    finally:
        release.set()
        for holder in holders:
            holder.join(5)
    if slot:
        # A name, or a service whose host libpq reads and looks up itself, waits for a slot: with every slot held by
        # a stalled connect it is refused at its deadline and never started.
        assert calls == []
    else:
        # Nothing to look up: stalled lookups never hold it up. psycopg still gets exactly the parameters and driver
        # options it gets without a deadline (TLS and environment untouched), in a connect thread.
        assert calls == [(conninfo, options, 'rota-db-connect')]
    assert len(made) == CONNECT_SLOTS and _free_connect_slots() == CONNECT_SLOTS


@pytest.mark.postgres
def test_a_numeric_host_connects_while_the_connector_is_saturated(pg, monkeypatch):
    for name in CONNECT_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)
    url = make_url(pg.settings.database_url)
    address = socket.gethostbyname(url.host or '127.0.0.1')
    numeric = url.set(host=address).render_as_string(hide_password=False)
    engine = database.make_engine(numeric, settings=replace(pg.settings, database_url=numeric, db_pool_size=1,
                                                            db_max_overflow=0))
    release, made, holders = _saturate_the_connector()
    try:
        with database.transaction(engine, deadline=monotonic() + 0.5) as db:
            assert db.scalar(text('SELECT 1')) == 1
    finally:
        release.set()
        for holder in holders:
            holder.join(5)
        engine.dispose()
    assert len(made) == CONNECT_SLOTS and _free_connect_slots() == CONNECT_SLOTS


def test_a_connection_made_after_the_deadline_is_closed_and_never_handed_out():
    release, made, threads = Event(), [], []

    def late_connect():
        threads.append(current_thread())
        release.wait(HOLD_SECONDS)
        made.append(_LateConnection())
        return made[-1]

    deadline = monotonic() + 0.3
    with pytest.raises(database.DatabaseWriteTimeout):
        database._connect_within(late_connect, deadline)
    assert _time_ran_out(deadline) and made == []
    release.set()
    thread, = threads
    thread.join(5)
    # The caller gave up at its deadline; the connection that arrived later was closed in its thread, and its slot
    # came free.
    assert [connection.closed for connection in made] == [True]
    assert _free_connect_slots() == CONNECT_SLOTS


def test_a_connect_whose_deadline_passes_while_it_waits_for_a_slot_never_starts(monkeypatch):
    clock = _controlled_clock(monkeypatch)

    class Slots:
        taken = returned = 0

        def acquire(self, timeout):
            self.taken += 1
            clock.offset += 60  # a slot came free only after the deadline
            return True

        def release(self):
            self.returned += 1

    slots, started = Slots(), []
    monkeypatch.setattr(database, '_connect_slots', slots)
    with pytest.raises(database.DatabaseWriteTimeout):
        database._connect_within(lambda: started.append(True), clock.monotonic() + 30)
    assert (slots.taken, slots.returned, started) == (1, 1, [])


@pytest.mark.skipif(not hasattr(os, 'register_at_fork'), reason='this platform cannot fork')
def test_a_forked_process_gets_every_connect_slot():
    release, _, holders = _saturate_the_connector()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', DeprecationWarning)  # forking with threads running is the case under test
            pid = os.fork()
        if pid == 0:
            # The parent's connects hold its slots; none of their threads exist here to free them. A connect here
            # still runs and answers within its deadline.
            try:
                code = 0 if database._connect_within(lambda: 'connected', time.monotonic() + 2) == 'connected' else 1
            except BaseException:
                code = 2
            os._exit(code)
        _, status = os.waitpid(pid, 0)
    finally:
        release.set()
        for holder in holders:
            holder.join(5)
    assert os.waitstatus_to_exitcode(status) == 0


@pytest.mark.parametrize('capable', [True, False], ids=['fork', 'no_fork'])
def test_the_fork_reset_is_registered_only_where_the_platform_forks(capable):
    registered = []
    platform = type('Platform', (), {})()
    if capable:
        platform.register_at_fork = lambda **hooks: registered.append(hooks)
    # A platform without register_at_fork (no fork) imports the module and connects as usual; nothing is registered.
    assert database._reset_connect_slots_in_forks(platform) is capable
    assert registered == ([{'after_in_child': database._reset_connect_slots}] if capable else [])


def test_a_stalled_lookup_after_a_host_that_did_not_resolve_ends_at_the_deadline(monkeypatch):
    release, finished = Event(), Event()

    def stall():
        # The first name is unknown at once; the second never answers until released.
        if lookups[-1][0] == 'stalled.rota.test':
            release.wait(HOLD_SECONDS)
            finished.set()

    lookups = _test_names(monkeypatch, {}, stall=stall)
    engine = database.make_engine('postgresql+psycopg://rota@/rota?host=unknown.rota.test:5432'
                                  '&host=stalled.rota.test:5432', settings=Settings(db_pool_size=1, db_max_overflow=0, db_pool_timeout_seconds=10))
    deadline = monotonic() + 0.3
    try:
        with pytest.raises(database.DatabaseWriteTimeout):
            with database.transaction(engine, deadline=deadline) as db:
                db.execute(text('SELECT 1'))
        assert _time_ran_out(deadline) and not finished.is_set()
    finally:
        release.set()
        for _, thread in lookups:
            thread.join(5)
        engine.dispose()
    # Both lookups ran once, as psycopg makes them, in the connect thread, never on the request's thread and never
    # again after the refusal.
    assert [(name, thread.name.startswith('rota-db-connect')) for name, thread in lookups] == [
        ('unknown.rota.test', True), ('stalled.rota.test', True)], lookups
    assert _free_connect_slots() == CONNECT_SLOTS


@pytest.mark.postgres
def test_a_named_host_connects_to_its_resolved_address_under_its_name(pg, monkeypatch):
    url = make_url(pg.settings.database_url)
    address = socket.gethostbyname(url.host or '127.0.0.1')
    lookups = _test_names(monkeypatch, {'db.rota.test': [address]})
    named = url.set(host='db.rota.test').render_as_string(hide_password=False)
    engine = database.make_engine(named, settings=replace(pg.settings, database_url=named, db_pool_size=1,
                                                          db_max_overflow=0))
    try:
        with database.transaction(engine, deadline=monotonic() + 30) as db:
            raw = db.connection().connection.driver_connection
            # libpq connects to the address found within the deadline and still checks the server as the name.
            assert (raw.info.host, raw.info.hostaddr) == ('db.rota.test', address)
            assert db.scalar(text('SELECT 1')) == 1
    finally:
        engine.dispose()
    assert [(name, thread.name.startswith('rota-db-connect')) for name, thread in lookups] == [('db.rota.test', True)]


@pytest.mark.postgres
@pytest.mark.parametrize('budget', [30, 0.3], ids=['next_host_within_deadline', 'deadline_first'])
def test_a_multihost_connect_tries_the_next_host_only_within_the_deadline(pg, monkeypatch, budget):
    url = make_url(pg.settings.database_url)
    relay = Relay(url.host or '127.0.0.1', url.port or 5432)
    _test_names(monkeypatch, {'silent.rota.test': ['127.0.0.1'], 'db.rota.test': ['127.0.0.1']})
    clock = _controlled_clock(monkeypatch)

    def spend_the_budget_here():
        clock.offset += 30 - budget  # the whole budget is left for the first host's attempt
        clock.run()

    limits = _connect_limits(monkeypatch, spend_the_budget_here)
    try:
        with Silent() as silent_port:
            hosts = url.set(host=None, port=None).update_query_dict(
                {'host': [f'silent.rota.test:{silent_port}', f'db.rota.test:{relay.port}']})
            rendered = hosts.render_as_string(hide_password=False)
            # psycopg's configured connect timeout for each host is two seconds.
            engine = database.make_engine(rendered, settings=replace(
                pg.settings, database_url=rendered, db_pool_size=1, db_max_overflow=0, db_pool_timeout_seconds=2))
            try:
                clock.hold()
                deadline = clock.monotonic() + 30
                if budget > 2:
                    with database.transaction(engine, deadline=deadline) as db:
                        raw = db.connection().connection.driver_connection
                        assert (raw.info.host, raw.info.port) == ('db.rota.test', relay.port)
                        assert db.scalar(text('SELECT 1')) == 1
                else:
                    with pytest.raises(database.DatabaseWriteTimeout):
                        with database.transaction(engine, deadline=deadline) as db:
                            db.execute(text('SELECT 1'))
                assert _time_ran_out(deadline) is (budget < 2)
                assert engine.pool.checkedout() == 0
            finally:
                engine.dispose()
        accepted = (len(relay.sockets) - 1) // 2
    finally:
        relay.close()
    if budget > 2:
        # The silent host had its configured timeout, as without a deadline; then the next host answered.
        assert limits == [2, 2]
        assert accepted == 1
    else:
        # The deadline ended the first host's attempt, and the next host was never tried.
        limit, = limits
        assert 0 < limit <= budget, limit
        assert accepted == 0


@pytest.mark.postgres
def test_a_stalled_first_connect_initialization_ends_at_the_deadline(pg, monkeypatch):
    url = make_url(pg.settings.database_url)
    relay = Relay(url.host or '127.0.0.1', url.port or 5432)
    engine = _relayed_engine(pg, relay.port)
    clock = _controlled_clock(monkeypatch)
    stalled = []

    def stall_after_authentication(dbapi_connection, _record):
        # psycopg has connected and authenticated; SQLAlchemy's first-connect initialization queries the server next.
        stalled.append(dbapi_connection)
        relay.forwarding.clear()
        safety.start()
        clock.offset += 29.7  # connecting spent nothing: 0.3 s are left for the unanswered queries
        clock.run()

    event.listen(engine.pool, 'connect', stall_after_authentication, insert=True)
    safety = Timer(HOLD_SECONDS, relay.forwarding.set)
    try:
        clock.hold()
        deadline = clock.monotonic() + 30
        with pytest.raises(database.DatabaseWriteTimeout):
            with database.transaction(engine, deadline=deadline) as db:
                db.execute(text('SELECT 1'))
        assert _time_ran_out(deadline) and not relay.forwarding.is_set()
        event.remove(engine.pool, 'connect', stall_after_authentication)
        # The half-initialized connection was closed, never pooled, and its slot returned.
        assert [connection.closed for connection in stalled] == [True]
        assert (engine.pool.checkedout(), engine.pool.checkedin()) == (0, 0)
        relay.forwarding.set()
        with database.transaction(engine, deadline=clock.monotonic() + 30) as db:
            assert db.scalar(text('SELECT 1')) == 1
        # Initialization ran again, in full, on the next connection.
        assert engine.dialect.default_schema_name
    finally:
        safety.cancel()
        engine.dispose()
        relay.close()


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('first', [None, 30], ids=['first_without_deadline', 'first_with_later_deadline'])
def test_a_checkout_waits_for_another_first_connect_only_until_its_deadline(h, first):
    settings = replace(h.settings, db_pool_size=2, db_max_overflow=0, db_pool_timeout_seconds=10)
    engine = database.make_engine(settings.database_url, settings=settings)
    initializing, release, resumed, results = Event(), Event(), Event(), []

    def stall_first_initialization(_dbapi_connection, _record):
        # The first connection's connect listeners, the dialect's initialization among them, run under SQLAlchemy's
        # first-connect mutex; this one stalls there, as an unanswered initialization query does.
        if not initializing.is_set():
            initializing.set()
            release.wait(HOLD_SECONDS)
            resumed.set()

    def first_caller():
        try:
            with database.transaction(engine, deadline=None if first is None else monotonic() + first) as db:
                results.append(db.scalar(text('SELECT 1')))
        except BaseException as error:  # reported by the assertion below
            results.append(error)

    event.listen(engine.pool, 'connect', stall_first_initialization, insert=True)
    caller = Thread(target=first_caller, daemon=True)
    try:
        caller.start()
        assert initializing.wait(5)
        deadline = monotonic() + 0.3
        with pytest.raises(database.DatabaseWriteTimeout):
            with database.transaction(engine, deadline=deadline) as db:
                db.execute(text('SELECT 1'))
        assert _time_ran_out(deadline)
        assert not resumed.is_set() and not results, 'The first caller resumed before the short one gave up'
        release.set()
        caller.join(5)
        # The first caller's initialization completed as usual, and both slots serve later checkouts.
        assert results == [1]
        assert engine.pool.checkedout() == 0
        with database.transaction(engine, deadline=monotonic() + 30) as db:
            assert db.scalar(text('SELECT 1')) == 1
    finally:
        release.set()
        caller.join(5)
        engine.dispose()


@pytest.mark.postgres
@pytest.mark.parametrize('stall', ['statement', 'commit', 'rollback'])
def test_a_server_that_stops_answering_after_checkout_ends_by_the_reply_deadline(pg, monkeypatch, stall):
    url = make_url(pg.settings.database_url)
    relay = Relay(url.host or '127.0.0.1', url.port or 5432)
    engine = _relayed_engine(pg, relay.port)
    safety = Timer(HOLD_SECONDS, relay.forwarding.set)
    clock = _controlled_clock(monkeypatch)
    stalled, original = [], RuntimeError('the work failed')
    try:
        with database.transaction(engine, deadline=clock.monotonic() + 30) as db:
            assert db.scalar(text('SELECT 1')) == 1  # a pooled connection, checked out without a stall below
        clock.hold()
        with pytest.raises((database.DatabaseWriteTimeout, RuntimeError)) as refused:
            with database.transaction(engine, deadline=clock.monotonic() + 30) as db:
                db.execute(text('SELECT 1'))
                stalled.append(db.connection().connection.driver_connection)
                relay.forwarding.clear()
                safety.start()
                clock.offset += 29.7  # the answered part spent nothing: 0.3 s are left for the unanswered one
                clock.run()
                if stall == 'statement':
                    db.execute(text('SELECT 2'))
                elif stall == 'rollback':
                    raise original
                # commit: the transaction ends here and waits for the server's reply to COMMIT.
        # It gave up on the reply; the server was still silent.
        assert not relay.forwarding.is_set()
        # The original error stays the caller's; an unanswered exchange ends as a timeout whose reply was lost (a
        # read's COMMIT too: only a write's is reported as unconfirmed).
        assert refused.value is original if stall == 'rollback' else type(refused.value) is database.DatabaseReplyLost
        # The silent connection was closed, never lent again; the pool serves the next request.
        assert [connection.closed for connection in stalled] == [True]
        assert engine.pool.checkedout() == 0
        relay.forwarding.set()
        with database.transaction(engine, deadline=clock.monotonic() + 30) as db:
            assert db.scalar(text('SELECT 1')) == 1
            assert db.connection().connection.driver_connection is not stalled[0]
    finally:
        safety.cancel()
        engine.dispose()
        relay.close()


@pytest.mark.postgres
@pytest.mark.parametrize('stall', ['statement', 'commit'])
def test_an_unanswered_write_is_unconfirmed_only_once_its_commit_was_sent_and_never_retried(pg, monkeypatch, stall):
    url = make_url(pg.settings.database_url)
    relay = Relay(url.host or '127.0.0.1', url.port or 5432)
    engine = _relayed_engine(pg, relay.port)
    safety = Timer(HOLD_SECONDS, relay.forwarding.set)
    clock = _controlled_clock(monkeypatch)
    calls = []

    def stop_answering(*_):
        relay.forwarding.clear()
        safety.start()
        # The answered part spent nothing: 0.3 s are left for the unanswered one, which the driver times in real time.
        clock.offset += 29.7

    def write(db):
        calls.append(True)
        db.execute(text('SELECT 1'))
        if stall == 'statement':
            stop_answering()
            db.execute(text('SELECT 2'))  # never answered: COMMIT is never sent, so nothing can be saved

    # commit: everything up to COMMIT is answered; from COMMIT on, nothing more reaches the server, so whether the
    # write committed is unknown here.
    if stall == 'commit':
        event.listen(engine, 'commit', stop_answering, once=True)
    try:
        clock.hold()
        with pytest.raises(database.DatabaseWriteTimeout) as refused:
            database.retry_write(engine, write, deadline=clock.monotonic() + 30, serialize=False)
        # It gave up on the reply; the server was still silent.
        assert not relay.forwarding.is_set()
    finally:
        safety.cancel()
        relay.forwarding.set()
        engine.dispose()
        relay.close()
    # Unconfirmed only for a COMMIT that was sent; a timeout before it is an ordinary one. Either way the client is
    # told "could not confirm whether this change was saved", and the write is not repeated here.
    expected = database.DatabaseCommitUnconfirmed if stall == 'commit' else database.DatabaseWriteTimeout
    assert type(refused.value) is expected, refused.value
    assert refused.value.code == s.COMMAND_WRITE_TIMEOUT and s.UNAVAILABLE_OUTCOME[refused.value.code] == 'unknown'
    assert calls == [True]


@pytest.mark.postgres
def test_a_commit_whose_reply_is_lost_to_a_reset_is_saved_once_and_reported_unconfirmed(pg):
    from apps.api import models as m, rate_limit
    url = make_url(pg.settings.database_url)
    relay = Relay(url.host or '127.0.0.1', url.port or 5432)
    engine = _relayed_engine(pg, relay.port)
    scope, subject, window = 'lost-commit-reply', str(uuid4()), 86_400
    keys = {rate_limit.counter_key(scope, subject, window, m.now())[0]}
    # The server applies this COMMIT; its reply never reaches the client, whose connection is reset instead. A
    # connection failure before COMMIT is safe to retry; this one is not: the write may be saved.
    event.listen(engine, 'commit', lambda _connection: relay.lose_next_reply.set(), once=True)
    try:
        deadline = monotonic() + 30
        with pytest.raises(database.DatabaseWriteTimeout) as refused:
            # A rate counter: repeating its upsert would count one request twice.
            rate_limit.enforce(engine, scope, [subject], 1000, window, 'Too many', deadline=deadline)
        # The reset answered at once; nothing waited for the deadline.
        assert not _time_ran_out(deadline)
        assert relay.reply_lost.wait(5), 'The relay never withheld the reply'
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()
        relay.close()
    keys.add(rate_limit.counter_key(scope, subject, window, m.now())[0])
    direct = database.make_engine(pg.settings.database_url, settings=pg.settings)
    try:
        with direct.connect() as connection:
            hits = connection.execute(select(func.coalesce(func.sum(m.RateLimit.hits), 0))
                                      .where(m.RateLimit.key_hash.in_(keys))).scalar_one()
    finally:
        direct.dispose()
    # Saved once, never repeated, and reported as "could not confirm whether this change was saved".
    assert hits == 1, hits
    assert type(refused.value) is database.DatabaseCommitUnconfirmed
    assert refused.value.code == s.COMMAND_WRITE_TIMEOUT and s.UNAVAILABLE_OUTCOME[refused.value.code] == 'unknown'


@pytest.mark.postgres
def test_a_command_whose_final_commit_reply_is_lost_saves_once_and_recovers_by_key_on_the_same_pool(pg, caplog):
    from apps.api import models as m
    from apps.api.logging_setup import JsonFormatter
    from tests.test_planner_preview_writer import _cancel_the_trial_shift
    workspace, command = _cancel_the_trial_shift(pg)
    signed_in = pg.client('coordinator')
    url = make_url(pg.settings.database_url)
    relay = Relay(url.host or '127.0.0.1', url.port or 5432)
    relayed = url.set(host='127.0.0.1', port=relay.port).render_as_string(hide_password=False)
    settings = replace(pg.settings, database_url=relayed, db_pool_size=2, db_max_overflow=0)
    engine = database.make_engine(relayed, settings=settings)
    client = TestClient(create_app(settings, engine), base_url=settings.public_origin, cookies=signed_in.cookies,
                        headers=signed_in.headers)
    lost, key = [], str(uuid4())

    def lose_the_final_reply(connection):
        if (connection.info.get('rota_write') or {}).get('context', {}).get('command_kind') and not lost:
            lost.append(True)
            relay.lose_next_reply.set()  # the server applies the command's COMMIT; its reply never arrives

    event.listen(engine, 'commit', lose_the_final_reply)
    try:
        with caplog.at_level(logging.INFO):
            unknown = client.post('/api/commands', json=command, headers={'idempotency-key': key})
            assert relay.reply_lost.wait(5), 'The relay never withheld the reply'
            # The same client, on the same pool, sends the same request with the same key.
            recovered = client.post('/api/commands', json=command, headers={'idempotency-key': key})
        assert engine.pool.checkedout() == 0
        rendered = [JsonFormatter().format(record) for record in caplog.records]
    finally:
        event.remove(engine, 'commit', lose_the_final_reply)
        client.close()
        engine.dispose()
        relay.close()
    # "Could not confirm whether this change was saved"; the retry replays the one saved reply.
    assert unknown.status_code == 503, unknown.text
    assert unknown.json()['error']['code'] == s.COMMAND_WRITE_TIMEOUT
    assert s.UNAVAILABLE_OUTCOME[s.COMMAND_WRITE_TIMEOUT] == 'unknown'
    assert recovered.status_code == 200, recovered.text
    assert lost == [True]
    # One durable change: the rota is at the receipt's revision, and the key has one receipt.
    assert pg.detail(workspace)['workspace']['revision'] == recovered.json()['workspace']['revision']
    with pg.app.state.engine.connect() as connection:
        receipts = connection.scalar(select(func.count()).select_from(m.CommandReceipt)
                                     .where(m.CommandReceipt.key == key))
    assert receipts == 1, receipts
    # The timeout was logged, as codes and frames: no driver message, statement, server address or request text.
    assert any('"message": "write_commit_unconfirmed"' in line for line in rendered), rendered
    assert any('"message": "problem"' in line for line in rendered), rendered
    for marker in ('psycopg', '[SQL', 'server closed', 'consuming input', '127.0.0.1',
                   command['payload']['reason']):
        assert not any(marker in line for line in rendered), marker


@pytest.mark.parametrize('dialect', ['postgresql', 'sqlite'])
def test_no_statement_starts_once_setting_its_limits_used_up_the_deadline(monkeypatch, dialect):
    clock = _controlled_clock(monkeypatch)
    sent = []

    class Cursor:
        def execute(self, statement, *_):
            sent.append(statement)
            clock.offset += 60  # the round trip that set the limits outlasted the request's time

    connection = type('Connection', (), {'dialect': type('Dialect', (), {'name': dialect})()})()
    state = {'settings': Settings(), 'deadline': clock.monotonic() + 30, 'serializing': False, 'statement_limit': 0}
    with pytest.raises(database.DatabaseWriteTimeout):
        database._write_timeouts(connection, Cursor(), state)
    assert len(sent) == 1, sent  # the limits were set; the statement that followed never started


@pytest.mark.parametrize('h', ['sqlite'], indirect=True)
def test_a_sqlite_read_waits_for_a_held_writer_only_until_its_deadline(h):
    # Test-local: the busy limit outlasts the read's whole deadline, so only the deadline can end its wait.
    settings = replace(h.settings, command_lock_timeout_ms=10_000)
    engine = database.make_engine(settings.database_url, settings=settings)
    try:
        with engine.connect() as holder:
            holder.exec_driver_sql('BEGIN IMMEDIATE')
            with _held(lambda: holder.exec_driver_sql('ROLLBACK')) as over:
                with pytest.raises((OperationalError, database.DatabaseWriteTimeout)) as refused:
                    with database.transaction(engine, deadline=monotonic() + 0.3) as db:
                        # A rolled-back trial write, as a preparation pass makes, needs the held writer.
                        db.execute(text("UPDATE workspaces SET revision = revision WHERE id = 'none'"))
            assert not over.is_set()
            holder.exec_driver_sql('ROLLBACK')
        assert 'locked' in str(refused.value) or type(refused.value) is database.DatabaseWriteTimeout, refused.value
        # The pooled connection keeps its configured busy limit for the next caller.
        with engine.connect() as again:
            assert again.exec_driver_sql('PRAGMA busy_timeout').scalar() == 10_000
    finally:
        engine.dispose()


@pytest.mark.parametrize('h', ['sqlite'], indirect=True)
@pytest.mark.parametrize('side_write', ['idle_check', 'activity_fold'])
def test_a_contended_side_write_under_a_read_deadline_is_skipped_not_waited_for(h, monkeypatch, side_write):
    import sqlite3
    from apps.api import auth, models as m, session_activity
    # Test-local: a busy wait at the configured limit, or at the time left (5 s), would outlast the hold below.
    settings = replace(h.settings, command_lock_timeout_ms=10_000)
    engine = database.make_engine(settings.database_url, settings=settings)
    path = make_url(settings.database_url).database
    # The idle check reserves the activity store's writer; the fold takes the database writer.
    holder = sqlite3.connect(path + ('.activity.sqlite' if side_write == 'idle_check' else ''), isolation_level=None,
                             check_same_thread=False)
    clock = _controlled_clock(monkeypatch)
    outcome, busy = {}, {}

    def side(connection):
        # The request's time moved on, so a read deadline's limits change before the side write: they must not
        # replace its zero busy wait.
        clock.offset += 25
        raw = connection.connection.driver_connection
        try:
            if side_write == 'idle_check':
                session_activity.lock_idle_check(connection, 'department', 'session')
            else:
                auth._fold_session_activity('session', m.now(), 0, settings, connection)
        except Exception as error:
            outcome['error'] = error
        busy['after'] = raw.execute('PRAGMA busy_timeout').fetchone()[0]

    try:
        with database.transaction(engine) as db:
            db.execute(text('SELECT 1'))  # the activity store exists before the hold
        holder.execute('BEGIN IMMEDIATE')
        with _held(lambda: holder.execute('ROLLBACK'), seconds=3) as over:
            with database.transaction(engine, deadline=clock.monotonic() + 30) as db:
                db.execute(text('SELECT 1'))
                raw = db.connection().connection.driver_connection
                busy['before'] = raw.execute('PRAGMA busy_timeout').fetchone()[0]
                if side_write == 'idle_check':
                    side(db.connection())
                    # The read's next statement sets its limits again: the time left, never the zero inside.
                    db.execute(text('SELECT 1'))
                    busy['next'] = raw.execute('PRAGMA busy_timeout').fetchone()[0]
                else:
                    db.info['_session_activity'] = side  # folded after the read commits, as a signed-in request does
        # Refused as busy with the writer still held, as without a deadline.
        assert not over.is_set(), outcome
        holder.execute('ROLLBACK')
        assert engine.pool.checkedout() == 0
        with engine.connect() as again:
            assert again.exec_driver_sql('PRAGMA busy_timeout').scalar() == 10_000
    finally:
        holder.close()
        engine.dispose()
    if side_write == 'idle_check':
        assert type(outcome['error']) is database.DatabaseWriteTimeout, outcome
        # The pooled limit was restored inside the read.
        assert busy['after'] == busy['before'], busy
        assert 0 < busy['next'] <= 5_000, busy
    else:
        assert 'locked' in str(outcome['error']), outcome


@pytest.mark.parametrize('dialect', ['postgresql', 'sqlite'])
def test_a_scoped_lock_limit_holds_while_the_deadline_shrinks_before_each_statement(monkeypatch, dialect):
    clock = _controlled_clock(monkeypatch)

    class Cursor:
        def execute(self, *_):
            pass  # limits are read from the state below

    connection = type('Connection', (), {'dialect': type('Dialect', (), {'name': dialect})(), 'info': {}})()
    state = {'settings': Settings(command_lock_timeout_ms=10_000), 'deadline': clock.monotonic() + 20,
             'serializing': False, 'statement_limit': 0}
    connection.info['rota_read_deadline'] = state
    capped, after = [], []
    with database.lock_limit_at_most(connection, 1):
        for _ in range(3):
            database._write_timeouts(connection, Cursor(), state)
            capped.append(state['limits'])
            clock.offset += 1  # the request's time shrinks before the next statement
    database._write_timeouts(connection, Cursor(), state)
    after.append(state['limits'])
    # Every statement inside kept the 1 ms lock limit while its statement limit shrank with the time left.
    assert [lock for lock, _ in capped] == [1, 1, 1], capped
    statement_limits = [limit for _, limit in capped]
    assert statement_limits == sorted(statement_limits, reverse=True) and statement_limits[0] > statement_limits[-1]
    # Outside, the configured lock limit is back.
    assert after[0][0] == 10_000, after


@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('contended', [False, True], ids=['folded', 'policy_read_held'])
def test_a_postgres_fold_keeps_its_1ms_lock_limit_while_the_request_deadline_shrinks(h, monkeypatch, caplog,
                                                                                       contended):
    from datetime import timedelta
    from apps.api import auth, models as m, session_activity
    h.client('staff')  # a real session to fold into
    with h.app.state.engine.connect() as connection:
        session_id, department_id = connection.execute(
            select(m.Session.id, m.Session.department_id).where(m.Session.identity_id == h.seed['identities']['staff'])
            .order_by(m.Session.created_at.desc()).limit(1)).one()
        policy = session_activity.current_policy(connection, department_id)
    arrived = m.now() + timedelta(minutes=2)  # a minute or more after its last activity, so the fold records it
    # Test-local: far above the fold's own 1 ms, so the limits recorded below tell the two apart.
    settings = replace(h.settings, command_lock_timeout_ms=10_000)
    engine = database.make_engine(settings.database_url, settings=settings)
    clock = _controlled_clock(monkeypatch)
    folding, limits, outcome = [], [], {}

    def shrink(connection, *_):
        if folding:
            limits.append(connection.info['rota_read_deadline']['limits'])  # as set for this statement
            clock.offset += 1  # the request's time shrinks before the fold's next statement

    def fold(connection):
        folding.append(True)
        try:
            auth._fold_session_activity(session_id, arrived, policy, settings, connection)
        except Exception as error:
            outcome['error'] = error
            raise  # handled by the transaction, as in a request
        finally:
            folding.clear()

    event.listen(engine, 'before_cursor_execute', shrink)
    try:
        with ExitStack() as held, caplog.at_level(logging.WARNING, logger=database.log.name):
            if contended:
                # A policy change in progress: the fold's policy read needs this table.
                held.enter_context(h.app.state.engine.begin()).execute(
                    text('LOCK TABLE definition_history IN ACCESS EXCLUSIVE MODE'))
            with database.transaction(engine, deadline=clock.monotonic() + 20) as db:
                db.execute(text('SELECT 1'))
                db.info['_session_activity'] = fold  # folded after the read commits, as a signed-in request does
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine, 'before_cursor_execute', shrink)
        engine.dispose()
    with h.app.state.engine.connect() as connection:
        recorded = connection.scalar(select(m.Session.last_active_at).where(m.Session.id == session_id))
    # Each statement of the fold ran with the 1 ms lock limit while the request's time shrank.
    assert len(limits) >= 3 and {lock for lock, _ in limits} == {1}, limits
    statement_limits = [limit for _, limit in limits]
    assert statement_limits == sorted(statement_limits, reverse=True) and statement_limits[0] > statement_limits[-1]
    if contended:
        # Refused at its lock limit, the 1 ms every statement had; the request goes on without it.
        assert getattr(getattr(outcome.get('error'), 'orig', None), 'sqlstate', None) == '55P03', outcome
        assert 'session_activity_fold_unavailable' in {record.getMessage() for record in caplog.records}
        assert recorded is None or recorded < arrived
    else:
        assert 'error' not in outcome, outcome
        assert recorded == arrived, recorded


def test_each_sqlite_setup_statement_waits_only_for_the_time_left(monkeypatch):
    clock = _controlled_clock(monkeypatch)
    sent = []

    class Raw:
        def execute(self, statement, *_):
            sent.append(statement)
            if not statement.startswith('PRAGMA busy_timeout'):
                clock.offset += 10  # each setup step waited 10 s for another writer
            return type('Cursor', (), {'close': lambda self: None})()

    setup = database._SQLiteSetupWithinDeadline(Raw(), clock.monotonic() + 25, 30_000)
    setup.execute('PRAGMA journal_mode=WAL')
    setup.execute('PRAGMA synchronous=FULL')
    setup.execute('ATTACH DATABASE ? AS activity_store', ('synthetic',))
    with pytest.raises(database.DatabaseWriteTimeout):
        setup.execute('DETACH DATABASE activity_store')
    # Each step's busy limit is the time left when it starts, never the limit computed at the start of setup.
    busy = [int(statement.split('=')[1]) for statement in sent[0::2]]
    assert sent[1::2] == ['PRAGMA journal_mode=WAL', 'PRAGMA synchronous=FULL', 'ATTACH DATABASE ? AS activity_store']
    assert busy == pytest.approx([25_000, 15_000, 5_000], abs=50), busy
    assert setup.busy == busy[-1]
    # Nothing at all was sent once the time was gone.
    assert len(sent) == 6, sent


@pytest.mark.parametrize('h', ['sqlite'], indirect=True)
def test_a_cold_sqlite_connection_sets_up_within_the_checkout_deadline(h, tmp_path):
    import sqlite3
    path = tmp_path / 'cold.sqlite'
    url = f'sqlite:///{path}'
    # Test-local: the configured busy limit outlasts the deadline, so only the deadline can end the setup's wait.
    settings = replace(h.settings, database_url=url, command_lock_timeout_ms=10_000)
    engine = database.make_engine(url, settings=settings)
    # A new database file, not yet in WAL mode, held exclusively: switching it to WAL waits for the holder.
    holder = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    holder.execute('CREATE TABLE held (id INTEGER)')
    holder.execute('BEGIN EXCLUSIVE')
    try:
        deadline = monotonic() + 0.3
        with _held(lambda: holder.execute('ROLLBACK')) as over:
            with pytest.raises(database.DatabaseWriteTimeout):
                with database.transaction(engine, deadline=deadline) as db:
                    db.execute(text('SELECT 1'))
        assert _time_ran_out(deadline) and not over.is_set()
        holder.execute('ROLLBACK')
        # The setup's connection was dropped and its slot returned; the next one sets up with the configured limit.
        assert engine.pool.checkedout() == 0
        with database.transaction(engine, deadline=monotonic() + 30) as db:
            assert db.scalar(text('SELECT 1')) == 1
        with engine.connect() as again:
            assert again.exec_driver_sql('PRAGMA busy_timeout').scalar() == 10_000
            assert again.exec_driver_sql('PRAGMA journal_mode').scalar() == 'wal'
    finally:
        holder.close()
        engine.dispose()


@pytest.mark.postgres
def test_a_read_without_its_own_statement_limit_keeps_the_servers(pg):
    # The server (here, through the connection's options) limits statements to 200 ms; long-statement engines set
    # no read limit of their own and leave it in place. A read's 30 s deadline must not lengthen it.
    url = make_url(pg.settings.database_url).update_query_dict({'options': '-c statement_timeout=200'})
    limited = url.render_as_string(hide_password=False)
    engine = database.make_engine(limited, settings=replace(pg.settings, database_url=limited), long_statements=True)
    try:
        with pytest.raises(OperationalError) as refused:
            with database.transaction(engine, deadline=monotonic() + 30) as db:
                db.execute(text('SELECT pg_sleep(2)'))  # completes under any limit but the server's own
        assert refused.value.orig.sqlstate == '57014', refused.value
        with database.transaction(engine) as db:
            assert db.scalar(text("SELECT current_setting('statement_timeout')")) == '200ms'
    finally:
        engine.dispose()


def _engine(h):
    return database.make_engine(h.settings.database_url, settings=h.settings)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_read_under_a_deadline_ends_by_it_and_keeps_its_connection(h, monkeypatch):
    engine = _engine(h)
    clock = _controlled_clock(monkeypatch)
    postgres = engine.dialect.name == 'postgresql'
    slow = ('SELECT pg_sleep(5)' if postgres else
            'WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 30000000) SELECT count(*) FROM c')
    show = 'SELECT current_setting(\'lock_timeout\'), current_setting(\'statement_timeout\')' if postgres else 'SELECT 1'
    try:
        with database.transaction(engine) as db:
            configured = db.execute(text(show)).one()
        clock.hold()
        deadline = clock.monotonic() + 30
        with pytest.raises(OperationalError) as refused:
            with database.transaction(engine, deadline=deadline) as db:
                clock.offset += 29.7  # the checkout spent nothing: 0.3 s are left for the statement
                # After the module's own listener, so the statement's limits are set and it is sent next.
                event.listen(engine, 'before_cursor_execute', lambda *_: clock.run(), once=True)
                db.execute(text(slow))  # cancelled below, so it never ran to its end seconds later
        assert _time_ran_out(deadline)
        if postgres:
            assert refused.value.orig.sqlstate == '57014', refused.value
        else:
            assert 'interrupted' in str(refused.value), refused.value
        # The server cancelled the statement; the pooled connection serves the next read at its configured limits.
        with database.transaction(engine) as db:
            assert db.execute(text(show)).one() == configured
            assert db.execute(text(slow.replace('pg_sleep(5)', 'pg_sleep(0.4)').replace('30000000', '10'))).scalar() \
                is not None
    finally:
        engine.dispose()


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_no_checkout_starts_after_the_deadline(h):
    engine = _engine(h)
    checkouts = []

    def checkout(*_):
        checkouts.append(True)

    try:
        with database.transaction(engine) as db:
            db.execute(text('SELECT 1'))
        pooled = engine.pool.checkedin()
        event.listen(engine.pool, 'checkout', checkout)
        with pytest.raises(database.DatabaseWriteTimeout):
            with database.transaction(engine, deadline=monotonic() - 0.01):
                pass
        event.remove(engine.pool, 'checkout', checkout)
        # Nothing was checked out, so the pooled connection was neither pinged nor discarded.
        assert checkouts == []
        assert (engine.pool.checkedout(), engine.pool.checkedin()) == (0, pooled)
    finally:
        engine.dispose()


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_no_read_statement_starts_after_the_deadline(h, monkeypatch):
    engine = _engine(h)
    clock = _controlled_clock(monkeypatch)
    executed, stop = _executed(engine)
    try:
        with pytest.raises(database.DatabaseWriteTimeout):
            with database.transaction(engine, deadline=clock.monotonic() + 30) as db:
                db.execute(text('SELECT 1'))
                clock.offset += 60  # the request's time ran out between its two statements
                db.execute(text('SELECT 2'))
        assert engine.pool.checkedout() == 0
    finally:
        stop()
        engine.dispose()
    assert 'SELECT 1' in executed and 'SELECT 2' not in executed, executed


@pytest.mark.postgres
def test_an_expired_read_starts_no_diagnostic_and_keeps_its_timeout(pg, monkeypatch):
    engine = _engine(pg)
    clock = _controlled_clock(monkeypatch)
    statements, checkouts = [], []

    def statement(*args):
        statements.append(args[2])

    def checkout(*_):
        checkouts.append(True)

    original = database.DatabaseWriteTimeout()
    try:
        with pytest.raises(database.DatabaseWriteTimeout) as refused:
            with database.transaction(engine, deadline=clock.monotonic() + 30) as db:
                db.execute(text('SELECT 1'))
                clock.offset += 60  # the request's time ran out before the failure below
                event.listen(engine, 'before_cursor_execute', statement)
                event.listen(engine.pool, 'checkout', checkout)
                raise original
    finally:
        event.remove(engine, 'before_cursor_execute', statement)
        event.remove(engine.pool, 'checkout', checkout)
        engine.dispose()
    assert refused.value is original
    # Past the deadline nothing new starts: no diagnostic query and no other connection.
    assert (statements, checkouts) == ([], [])


@pytest.mark.postgres
def test_a_failed_diagnostic_keeps_the_original_timeout(pg, monkeypatch):
    engine = _engine(pg)

    def unavailable(*_args, **_kwargs):
        raise RuntimeError('diagnostic failed')

    monkeypatch.setattr(database, '_advisory_blockers', unavailable)
    original = database.DatabaseWriteTimeout()
    try:
        with pytest.raises(database.DatabaseWriteTimeout) as refused:
            with database.transaction(engine, deadline=monotonic() + 30) as db:
                db.execute(text('SELECT 1'))
                raise original
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()
    assert refused.value is original


def test_a_diagnostic_ends_by_the_deadline_and_never_starts_after_it(monkeypatch):
    monkeypatch.setattr(database, 'time', SimpleNamespace(monotonic=lambda: 100.0))
    settings = Settings()
    assert settings.command_lock_diagnostic_timeout_ms > 125
    assert database._settings_before(settings, None) is settings
    assert database._settings_before(settings, 99.875) is None
    bounded = database._settings_before(settings, 100.125)
    assert bounded.command_lock_diagnostic_timeout_ms == 125
    assert replace(bounded, command_lock_diagnostic_timeout_ms=settings.command_lock_diagnostic_timeout_ms) == settings


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('write', [False, True], ids=['read', 'write'])
def test_a_failed_rollback_keeps_the_original_error(h, monkeypatch, write):
    engine = _engine(h)
    rollback = Session.rollback

    def rollback_then_fail(self):
        rollback(self)
        raise RuntimeError('rollback failed')

    original = ValueError('original')
    try:
        with monkeypatch.context() as patch:
            patch.setattr(Session, 'rollback', rollback_then_fail)
            with pytest.raises(ValueError) as refused:
                with database.transaction(engine, write, deadline=monotonic() + 30) as db:
                    db.execute(text('SELECT 1'))
                    raise original
        assert refused.value is original
        assert database._checkout_deadline.get() is None
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('write', [False, True], ids=['read', 'write'])
def test_a_failed_rollback_and_close_keep_the_original_error_and_discard_the_connection(h, monkeypatch, write):
    engine = _engine(h)
    close = Connection.close
    used, closes = [], []

    def rollback_fails(self):
        raise RuntimeError('rollback failed')  # the transaction's state on the server is now unknown

    def close_fails_once(self):
        closes.append(True)
        if len(closes) == 1:
            raise RuntimeError('close failed')
        return close(self)

    original = ValueError('original')
    try:
        with monkeypatch.context() as patch:
            patch.setattr(Session, 'rollback', rollback_fails)
            patch.setattr(Connection, 'close', close_fails_once)
            with pytest.raises(ValueError) as refused:
                with database.transaction(engine, write, deadline=monotonic() + 30) as db:
                    db.execute(text('SELECT 1'))
                    used.append(db.connection().connection.dbapi_connection)
                    raise original
        assert refused.value is original
        assert (database._checkout_deadline.get(), database._reply_deadline.get()) == (None, None)
        # The damaged connection was discarded, never pooled: the next checkout gets a new one.
        assert engine.pool.checkedout() == 0
        with database.transaction(engine, deadline=monotonic() + 30) as db:
            assert db.scalar(text('SELECT 1')) == 1
            assert db.connection().connection.dbapi_connection is not used[0]
    finally:
        engine.dispose()
    assert closes, 'The transaction never closed its connection'


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('write', [False, True], ids=['read', 'write'])
@pytest.mark.parametrize('ended', ['succeeded', 'failed'])
def test_a_close_that_fails_before_closing_releases_and_discards_the_connection(h, monkeypatch, write, ended):
    # One connection in all: a slot kept by the failed close would leave the next checkout nothing to take.
    _, engine = _small_pool(h, pool_timeout=1)
    close = Connection.close
    used, closes = [], []

    def fails_before_closing(self):
        closes.append(True)
        if len(closes) == 1:
            raise RuntimeError('close failed')  # nothing was closed or returned to the pool
        return close(self)

    original = ValueError('original')

    def run():
        with database.transaction(engine, write, deadline=monotonic() + 30) as db:
            db.execute(text('SELECT 1'))
            used.append(db.connection().connection.dbapi_connection)
            if ended == 'failed':
                raise original

    try:
        with monkeypatch.context() as patch:
            patch.setattr(Connection, 'close', fails_before_closing)
            if ended == 'failed':
                # The error that ended the transaction stays the caller's.
                with pytest.raises(ValueError) as refused:
                    run()
                assert refused.value is original
            else:
                run()  # committed and confirmed: the failed close is logged, never the caller's outcome
        assert closes, 'The transaction never closed its connection'
        # Released and discarded: the one slot serves the next request with a new connection.
        assert engine.pool.checkedout() == 0
        with database.transaction(engine, deadline=monotonic() + 30) as db:
            assert db.scalar(text('SELECT 1')) == 1
            assert db.connection().connection.dbapi_connection is not used[0]
    finally:
        engine.dispose()


@pytest.fixture
def fresh_faults(monkeypatch):
    """This process's fault record and quarantine, empty for the test and restored after it."""
    from weakref import WeakKeyDictionary
    monkeypatch.setattr(database, '_faults', {})
    monkeypatch.setattr(database, '_engine_faults', WeakKeyDictionary())
    monkeypatch.setattr(database, '_quarantined', set())


def _service_faults(h, engine=None):
    # Service health reports the engine's fault whether or not a worker is running (no worker runs here).
    app = create_app(h.settings, engine) if engine is not None else h.app
    return TestClient(app, base_url=h.settings.public_origin).get('/health/service').json().get('faults')


def _driver_closed(raw):
    if isinstance(raw, psycopg.Connection):
        return raw.closed
    try:
        raw.execute('SELECT 1')
    except sqlite3.ProgrammingError:
        return True
    return False


def _fails(*_args, **_kwargs):
    raise RuntimeError('synthetic discard failure')


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('write', [False, True], ids=['read', 'write'])
def test_a_failed_rollback_and_discard_quarantine_the_connection_and_keep_the_original_error(
        h, monkeypatch, fresh_faults, write):
    engine = _engine(h)
    used = []

    def rollback_fails(self):
        raise RuntimeError('rollback failed')  # the transaction's state on the server is now unknown

    original = ValueError('original')
    try:
        with monkeypatch.context() as patch:
            patch.setattr(Session, 'rollback', rollback_fails)
            patch.setattr(Connection, 'invalidate', _fails)
            with pytest.raises(ValueError) as refused:
                with database.transaction(engine, write, deadline=monotonic() + 30) as db:
                    db.execute(text('SELECT 1'))
                    used.append(db.connection().connection.dbapi_connection)
                    raise original
        assert refused.value is original
        # Quarantined once, and visible to service health as a code and count only.
        assert database.operational_faults(engine) == {'database_connection_quarantined': 1}
        assert _service_faults(h, engine) == {'database_connection_quarantined': 1}
        assert _service_faults(h) is None
        # Never lent again: the next checkout gets a new connection, which works.
        with database.transaction(engine, deadline=monotonic() + 30) as db:
            assert db.scalar(text('SELECT 1')) == 1
            assert db.connection().connection.dbapi_connection is not used[0]
    finally:
        engine.dispose()
    # Closed, so the server ended its transaction and released what it held.
    assert _driver_closed(used[0])


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_failed_cleanup_and_discard_after_a_confirmed_commit_quarantine_without_repeating_the_write(
        h, monkeypatch, fresh_faults, caplog):
    from apps.api import models as m, rate_limit
    engine = _engine(h)
    hit, counted = rate_limit.hit, []

    def close_fails(self):
        # Transient, so retry_write would rerun the write if it reached it; nothing was closed.
        lost = Exception('synthetic connection failure')
        lost.sqlstate = '08006'
        raise OperationalError('ROLLBACK', {}, lost)

    def counting(connection, *args, **kwargs):
        counted.append(connection.connection.dbapi_connection)
        return hit(connection, *args, **kwargs)

    scope, subject, window = 'quarantine-after-commit', str(uuid4()), 86_400
    keys = {rate_limit.counter_key(scope, subject, window, m.now())[0]}
    monkeypatch.setattr(rate_limit, 'hit', counting)
    try:
        with caplog.at_level(logging.WARNING, logger=database.log.name):
            with monkeypatch.context() as patch:
                patch.setattr(Connection, 'close', close_fails)
                patch.setattr(Connection, 'invalidate', _fails)
                # Committed and confirmed: the caller's outcome is success, whatever cleanup and discard did.
                rate_limit.enforce(engine, scope, [subject], 1000, window, 'Too many', deadline=monotonic() + 30)
        keys.add(rate_limit.counter_key(scope, subject, window, m.now())[0])
        assert database.operational_faults(engine) == {'database_connection_quarantined': 1}
        assert _service_faults(h, engine) == {'database_connection_quarantined': 1}
        assert _service_faults(h) is None
        with database.transaction(engine, deadline=monotonic() + 30) as db:
            hits = db.scalar(select(func.coalesce(func.sum(m.RateLimit.hits), 0)).where(m.RateLimit.key_hash.in_(keys)))
            fresh = db.connection().connection.dbapi_connection
    finally:
        engine.dispose()
    # Counted once, in one transaction, never repeated; the quarantined connection was closed and never lent again.
    assert (len(counted), hits) == (1, 1), (counted, hits)
    assert fresh is not counted[0] and _driver_closed(counted[0])
    logged = {record.getMessage() for record in caplog.records}
    assert {'transaction_cleanup_failed', 'transaction_discard_failed', 'database_connection_quarantined'} <= logged
    assert 'synthetic' not in caplog.text


# Logged only when a rollback, cleanup or discard itself fails; a lost connection must cause none of them.
CLEANUP_FAILURES = {'transaction_rollback_failed', 'transaction_cleanup_failed', 'transaction_discard_failed'}


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('attempts', [1, 2], ids=['original_error', 'retried_before_commit'])
def test_a_connection_lost_in_an_orm_flush_keeps_its_error_retries_before_commit_and_reuses_the_pool(
        h, caplog, attempts):
    from datetime import timedelta
    from apps.api import models as m
    # One connection in all: a lost connection kept checked out would leave the retry nothing to take.
    _, engine = _small_pool(h, pool_timeout=1)
    key, used, lost = uuid4().hex, [], []
    failure = engine.dialect.loaded_dbapi.OperationalError('synthetic connection failure')

    def lose_the_insert(_connection, _cursor, statement, *_):
        if statement.lstrip().upper().startswith('INSERT INTO RATE_LIMITS') and not lost:
            lost.append(True)
            raise failure  # before COMMIT: nothing of this attempt is saved

    def disconnected(context):
        if context.original_exception is failure:
            context.is_disconnect = True  # as the driver reports a lost connection

    def write(db):
        used.append(db.connection().connection.dbapi_connection)
        db.add(m.RateLimit(key_hash=key, hits=1, expires_at=m.now() + timedelta(hours=1)))  # sent by the ORM flush

    event.listen(engine, 'before_cursor_execute', lose_the_insert)
    event.listen(engine, 'handle_error', disconnected)
    try:
        with caplog.at_level(logging.WARNING, logger=database.log.name):
            if attempts == 1:
                with pytest.raises(OperationalError) as refused:
                    database.retry_write(engine, write, attempts=1, serialize=False)
                # The caller sees the loss itself, not an error from the rollback that followed it.
                assert refused.value.orig is failure and refused.value.connection_invalidated, refused.value
            else:
                database.retry_write(engine, write, attempts=2, serialize=False)
        assert engine.pool.checkedout() == 0
        with database.transaction(engine, deadline=monotonic() + 30) as db:
            saved = db.scalar(select(func.count()).select_from(m.RateLimit).where(m.RateLimit.key_hash == key))
            fresh = db.connection().connection.dbapi_connection
    finally:
        event.remove(engine, 'before_cursor_execute', lose_the_insert)
        event.remove(engine, 'handle_error', disconnected)
        engine.dispose()
    # A loss before COMMIT is retried once and saved once; the lost connection was discarded and its slot reused.
    assert lost == [True] and len(used) == attempts and saved == attempts - 1, (lost, used, saved)
    assert used[0] is not fresh and all(connection is not used[0] for connection in used[1:])
    assert not CLEANUP_FAILURES & {record.getMessage() for record in caplog.records}, caplog.text


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_transient_cleanup_failure_after_a_confirmed_commit_never_repeats_the_write(h, monkeypatch, caplog):
    from apps.api import models as m, rate_limit
    # One connection in all: the slot must come back even though its close failed.
    _, engine = _small_pool(h, pool_timeout=1)
    close, hit = Connection.close, rate_limit.hit
    closes, counted = [], []

    def fails_before_closing(self):
        closes.append(True)
        if len(closes) == 1:
            # Transient, so retry_write would rerun the write if it reached it; nothing was closed yet.
            lost = Exception('synthetic connection failure')
            lost.sqlstate = '08006'
            raise OperationalError('ROLLBACK', {}, lost)
        return close(self)

    def counting(connection, *args, **kwargs):
        counted.append(connection.connection.dbapi_connection)
        return hit(connection, *args, **kwargs)

    scope, subject, window = 'cleanup-after-commit', str(uuid4()), 86_400
    keys = {rate_limit.counter_key(scope, subject, window, m.now())[0]}
    monkeypatch.setattr(rate_limit, 'hit', counting)
    try:
        with caplog.at_level(logging.WARNING, logger=database.log.name):
            with monkeypatch.context() as patch:
                patch.setattr(Connection, 'close', fails_before_closing)
                # A rate counter through retry_write: repeating its upsert would count one request twice.
                rate_limit.enforce(engine, scope, [subject], 1000, window, 'Too many', deadline=monotonic() + 30)
        keys.add(rate_limit.counter_key(scope, subject, window, m.now())[0])
        assert engine.pool.checkedout() == 0
        with database.transaction(engine, deadline=monotonic() + 30) as db:
            hits = db.scalar(select(func.coalesce(func.sum(m.RateLimit.hits), 0)).where(m.RateLimit.key_hash.in_(keys)))
            fresh = db.connection().connection.dbapi_connection
    finally:
        engine.dispose()
    # Counted once, in one transaction; the failed close was logged, and its connection discarded, not pooled.
    assert (len(closes) >= 2, len(counted), hits) == (True, 1, 1), (closes, counted, hits)
    assert fresh is not counted[0]
    assert 'transaction_cleanup_failed' in {record.getMessage() for record in caplog.records}, caplog.text


def test_rollback_and_cleanup_share_one_allowance_past_the_deadline(monkeypatch):
    clock = _controlled_clock(monkeypatch)
    clock.hold()

    def allowances():
        deadline = clock.monotonic() - 1  # the work outlasted the request's time
        until = database._allow_cleanup(deadline)
        assert until == clock.monotonic() + database._REPLY_ALLOWANCE
        clock.offset += 0.2  # the rollback took most of the allowance
        # Cleanup that follows ends at the same moment; it never starts an allowance of its own.
        assert database._allow_cleanup(deadline, until) == until == database._reply_deadline.get()
        assert database._allow_cleanup(None) is None

    # A copied context, so the reply deadline set here never reaches later tests on this worker.
    copy_context().run(allowances)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_transaction_gives_its_rollback_and_cleanup_one_allowance(h, monkeypatch):
    engine = _engine(h)
    clock = _controlled_clock(monkeypatch)
    rollback, close, ends = Session.rollback, Connection.close, {}

    def slow_rollback(self):
        ends['rollback'] = database._reply_deadline.get()
        clock.offset += 0.1  # the rollback's reply took part of the allowance; the real one still fits in the rest
        return rollback(self)

    def remember_cleanup(self):
        ends.setdefault('cleanup', database._reply_deadline.get())
        return close(self)

    original = ValueError('original')
    try:
        with monkeypatch.context() as patch:
            patch.setattr(Session, 'rollback', slow_rollback)
            patch.setattr(Connection, 'close', remember_cleanup)
            with pytest.raises(ValueError) as refused:
                with database.transaction(engine, True, deadline=clock.monotonic() + 30) as db:
                    db.execute(text('SELECT 1'))
                    clock.offset += 60  # the work outlasted the request's time
                    raise original
        assert refused.value is original
        # One absolute end for both, from when the rollback began past the deadline; not a fresh one for cleanup.
        assert ends['rollback'] is not None and ends['cleanup'] == ends['rollback'], ends
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('failing', [Session, Connection], ids=['session_close', 'connection_close'])
def test_the_checkout_deadline_resets_even_when_cleanup_fails(h, monkeypatch, failing):
    engine = _engine(h)
    close = failing.close
    failed = []

    def close_then_fail(self):
        monkeypatch.setattr(failing, 'close', close)  # only the first close fails
        close(self)
        failed.append(True)
        raise RuntimeError('close failed')

    def fail_to_clean_up():
        # Committed and confirmed, so the failed close is logged, not raised.
        with database.transaction(engine, deadline=monotonic() + 30) as db:
            session = db
            db.execute(text('SELECT 1'))
        return database._checkout_deadline.get(), session.info

    try:
        monkeypatch.setattr(failing, 'close', close_then_fail)
        # A copied context, so a deadline left behind fails this test only, not later ones on this worker.
        left_behind, info = copy_context().run(fail_to_clean_up)
        assert failed == [True], 'The cleanup never failed'
        assert left_behind is None
        assert info == {}
        assert engine.pool.checkedout() == 0
    finally:
        monkeypatch.setattr(failing, 'close', close)
        engine.dispose()
