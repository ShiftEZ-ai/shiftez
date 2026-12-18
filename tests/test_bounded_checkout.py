"""A request deadline bounds every connection checkout: pool wait, connection startup and health check."""
from contextlib import ExitStack
from contextvars import copy_context
from dataclasses import replace
import inspect
import os
import selectors
import socket
from threading import Event, Thread, Timer, current_thread
import time
from time import monotonic
import warnings

import psycopg
import psycopg.types.string
import pytest
from fastapi.testclient import TestClient
from psycopg._conninfo_attempts import conninfo_attempts
from psycopg._conninfo_utils import get_param
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy import event, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout
from sqlalchemy.orm import Session

from apps.api import db as database
from apps.api.main import create_app
from packages.contracts import schemas as s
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


class _Clock:
    """The database module's clock, moved forward by the test instead of waiting; every other function is real."""

    def __init__(self):
        self.offset = 0.0

    def monotonic(self):
        return monotonic() + self.offset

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

    for name in ('PGHOST', 'PGHOSTADDR', 'PGPORT'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(socket, 'getaddrinfo', getaddrinfo)
    return lookups


def test_the_private_driver_and_pool_hooks_keep_their_shape():
    # The bounded checkout relies on these; an upgrade that changes them must fail here, not in a request.
    from psycopg import errors, waiting
    from psycopg._conninfo_attempts import _resolve_hostnames
    from psycopg._conninfo_utils import split_attempts
    from psycopg.connection import _WAIT_INTERVAL
    from sqlalchemy.pool import QueuePool
    from sqlalchemy.util.queue import Queue

    assert issubclass(errors._WaitTimeout, Exception) and _WAIT_INTERVAL > 0
    assert list(inspect.signature(psycopg.Connection._connect_gen).parameters) == ['conninfo']
    assert list(inspect.signature(psycopg.Connection.wait).parameters) == ['self', 'gen', 'interval', 'timeout']
    assert list(inspect.signature(waiting.wait_conn).parameters)[:3] == ['gen', 'interval', 'timeout']
    assert list(inspect.signature(_resolve_hostnames).parameters) == ['params']
    assert list(inspect.signature(split_attempts).parameters) == ['params']
    assert QueuePool._queue_class is not None
    assert list(inspect.signature(Queue.get).parameters) == ['self', 'block', 'timeout']


def test_host_resolution_keeps_each_host_its_port_and_order(monkeypatch):
    _test_names(monkeypatch, {'a.rota.test': ['192.0.2.1', '192.0.2.2']})
    deadline = monotonic() + 30
    params = conninfo_to_dict('host=a.rota.test,/run/postgresql,b.rota.test,192.0.2.3 port=5001,5002,5003,5004 '
                              'dbname=rota', context=object())
    # Both addresses of the first name, in order; a socket path and an address need no lookup; as in psycopg, a
    # name that does not resolve is skipped. libpq keeps each name for its TLS checks.
    assert database._resolved_hosts(params, deadline) == {
        'host': 'a.rota.test,a.rota.test,/run/postgresql,192.0.2.3',
        'hostaddr': '192.0.2.1,192.0.2.2,,192.0.2.3', 'port': '5001,5001,5002,5004'}
    with pytest.raises(psycopg.OperationalError, match="failed to resolve host 'b.rota.test'"):
        database._resolved_hosts(conninfo_to_dict('host=b.rota.test'), deadline)
    assert database._resolved_hosts(conninfo_to_dict('dbname=rota'), deadline) == {}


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
    # Without a deadline psycopg looks the name up itself; with one, a resolver thread does, within the deadline.
    (name, thread), = lookups
    assert name == 'unknown.rota.test'
    assert thread.name.startswith('rota-db-resolve') is bounded, thread


def test_a_stalled_host_lookup_ends_at_the_deadline_and_finishes_on_its_own(monkeypatch):
    release, finished = Event(), Event()

    def stall():
        release.wait(5)  # a regression fails on the elapsed time below instead of hanging
        finished.set()

    lookups = _test_names(monkeypatch, {}, stall=stall)
    engine = database.make_engine('postgresql+psycopg://rota@stalled.rota.test:5432/rota',
                                  settings=Settings(db_pool_size=1, db_max_overflow=0, db_pool_timeout_seconds=10))
    try:
        started = monotonic()
        with pytest.raises(database.DatabaseWriteTimeout):
            with database.transaction(engine, deadline=started + 0.3) as db:
                db.execute(text('SELECT 1'))
        elapsed = monotonic() - started
        assert engine.pool.checkedout() == 0
    finally:
        release.set()
        engine.dispose()
    assert 0.3 - SLACK <= elapsed <= 0.3 + SLACK, elapsed
    # One lookup, off the request's thread, which ends once the resolver answers; nothing retries it. It runs in a
    # daemon thread, so process exit never waits for it, and its slot is free again once it ends.
    (name, thread), = lookups
    assert (name, thread.name.startswith('rota-db-resolve'), thread.daemon) == ('stalled.rota.test', True, True)
    assert finished.wait(5)
    thread.join(5)
    assert _free_resolver_slots() == RESOLVER_SLOTS


# The resolver's slot count (apps.api.db._RESOLVER_SLOTS), spelled out so a resolver without slots fails on behaviour.
RESOLVER_SLOTS = 4


def _free_resolver_slots():
    """How many resolver slots are free now (each taken without waiting, then given back)."""
    slots, free = database._resolver_slots, 0
    while slots.acquire(blocking=False):
        free += 1
    for _ in range(free):
        slots.release()
    return free


def _saturate_the_resolver(monkeypatch):
    """Hold every resolver slot with a lookup that does not answer until the returned release is set. Returns the
    lookups made so far, the release, and the threads that hold the slots."""
    release, all_stalled, stalled = Event(), Event(), []

    def stall():
        stalled.append(True)
        if len(stalled) == RESOLVER_SLOTS:
            all_stalled.set()
        release.wait(5)  # a regression fails on its own assertion instead of hanging

    lookups = _test_names(monkeypatch, {'held.rota.test': ['192.0.2.1']}, stall=stall)
    deadline = monotonic() + 30
    holders = [Thread(target=lambda: database._resolved_hosts(conninfo_to_dict('host=held.rota.test'), deadline),
                      daemon=True) for _ in range(RESOLVER_SLOTS)]
    for holder in holders:
        holder.start()
    assert all_stalled.wait(5), 'The lookups never started'
    return lookups, release, holders


def test_a_saturated_resolver_refuses_at_the_deadline_and_queues_nothing(monkeypatch):
    lookups, release, holders = _saturate_the_resolver(monkeypatch)
    try:
        started = monotonic()
        with pytest.raises(database.DatabaseWriteTimeout):
            database._resolved_hosts(conninfo_to_dict('host=late.rota.test'), started + 0.3)
        elapsed = monotonic() - started
        # Addresses, socket paths and the default host need no lookup, so they never wait for a slot.
        started = monotonic()
        assert database._resolved_hosts(conninfo_to_dict('host=192.0.2.9,/run/postgresql, port=5001,5002,5003'),
                                        started + 0.3) == {
            'host': '192.0.2.9,/run/postgresql,', 'hostaddr': '192.0.2.9,,', 'port': '5001,5002,5003'}
        assert monotonic() - started < 0.1
    finally:
        release.set()
        for holder in holders:
            holder.join(5)
        for _, thread in lookups:
            thread.join(5)
    assert 0.3 - SLACK <= elapsed <= 0.3 + SLACK, elapsed
    # The refused lookup was never queued, so it never ran, even once slots came free; every slot is free again.
    assert [name for name, _ in lookups] == ['held.rota.test'] * RESOLVER_SLOTS, lookups
    assert database._RESOLVER_SLOTS == RESOLVER_SLOTS and _free_resolver_slots() == RESOLVER_SLOTS


@pytest.mark.postgres
def test_a_numeric_host_connects_while_the_resolver_is_saturated(pg, monkeypatch):
    url = make_url(pg.settings.database_url)
    address = socket.gethostbyname(url.host or '127.0.0.1')
    numeric = url.set(host=address).render_as_string(hide_password=False)
    engine = database.make_engine(numeric, settings=replace(pg.settings, database_url=numeric, db_pool_size=1,
                                                            db_max_overflow=0))
    lookups, release, holders = _saturate_the_resolver(monkeypatch)
    try:
        with database.transaction(engine, deadline=monotonic() + 0.5) as db:
            assert db.scalar(text('SELECT 1')) == 1
    finally:
        release.set()
        for holder in holders:
            holder.join(5)
        engine.dispose()
    assert [name for name, _ in lookups] == ['held.rota.test'] * RESOLVER_SLOTS, lookups


def test_a_lookup_whose_deadline_passes_while_it_waits_for_a_slot_never_starts(monkeypatch):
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
    monkeypatch.setattr(database, '_resolver_slots', slots)
    with pytest.raises(database.DatabaseWriteTimeout):
        database._resolve_within(lambda: started.append(True), clock.monotonic() + 30)
    assert (slots.taken, slots.returned, started) == (1, 1, [])


def test_a_forked_process_gets_every_resolver_slot(monkeypatch):
    lookups, release, holders = _saturate_the_resolver(monkeypatch)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', DeprecationWarning)  # forking with threads running is the case under test
            pid = os.fork()
        if pid == 0:
            # The parent's lookups hold its slots; none of their threads exist here to free them. A lookup here
            # still runs and answers (this name is unknown) within its deadline.
            def unknown(*_args, **_kwargs):
                raise socket.gaierror(socket.EAI_NONAME, 'Name or service not known')

            socket.getaddrinfo = unknown
            try:
                database._resolved_hosts(conninfo_to_dict('host=fresh.rota.test'), time.monotonic() + 2)
                code = 1
            except psycopg.OperationalError:
                code = 0
            except BaseException:
                code = 2
            os._exit(code)
        _, status = os.waitpid(pid, 0)
    finally:
        release.set()
        for holder in holders:
            holder.join(5)
    assert os.waitstatus_to_exitcode(status) == 0


@pytest.mark.parametrize('conninfo, pghost', [
    ('host=a.rota.test,,/run/postgresql,192.0.2.3 port=5001,5002,5003,5004', None),
    ('host=,a.rota.test', None),
    ('dbname=rota', 'a.rota.test'),
    ('dbname=rota port=6000', 'a.rota.test,b.rota.test'),
    ('host=a.rota.test,b.rota.test hostaddr=192.0.2.7,', None),
    ('host=c.rota.test,b.rota.test', None),
], ids=['mixed', 'default_first', 'default_from_env', 'hosts_from_env', 'partly_resolved', 'unknown_skipped'])
def test_resolution_tries_exactly_what_psycopg_would(monkeypatch, conninfo, pghost):
    lookups = _test_names(monkeypatch, {'a.rota.test': ['192.0.2.1', '192.0.2.2'], 'b.rota.test': ['192.0.2.4']})
    if pghost:
        monkeypatch.setenv('PGHOST', pghost)
    params = conninfo_to_dict(conninfo)
    # As libpq reads each attempt: an empty value is the default, a PG* variable fills a missing one.
    tried = lambda attempts: [{key: get_param(attempt, key) or None for key in ('host', 'hostaddr', 'port', 'dbname')}
                              for attempt in attempts]
    expected = tried(conninfo_attempts(params))
    rewritten = {**params, **database._resolved_hosts(params, monotonic() + 30)}
    looked_up = len(lookups)
    # Given the rewritten parameters, psycopg tries the same hosts, addresses and ports, without looking up again.
    assert tried(conninfo_attempts(rewritten)) == expected
    assert len(lookups) == looked_up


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
    assert [(name, thread.name.startswith('rota-db-resolve')) for name, thread in lookups] == [('db.rota.test', True)]


@pytest.mark.postgres
@pytest.mark.parametrize('budget', [30, 0.3], ids=['next_host_within_deadline', 'deadline_first'])
def test_a_multihost_connect_tries_the_next_host_only_within_the_deadline(pg, monkeypatch, budget):
    url = make_url(pg.settings.database_url)
    relay = Relay(url.host or '127.0.0.1', url.port or 5432)
    _test_names(monkeypatch, {'silent.rota.test': ['127.0.0.1'], 'db.rota.test': ['127.0.0.1']})
    try:
        with Silent() as silent_port:
            hosts = url.set(host=None, port=None).update_query_dict(
                {'host': [f'silent.rota.test:{silent_port}', f'db.rota.test:{relay.port}']})
            rendered = hosts.render_as_string(hide_password=False)
            # psycopg's configured connect timeout for each host is two seconds.
            engine = database.make_engine(rendered, settings=replace(
                pg.settings, database_url=rendered, db_pool_size=1, db_max_overflow=0, db_pool_timeout_seconds=2))
            try:
                started = monotonic()
                if budget > 2:
                    with database.transaction(engine, deadline=started + budget) as db:
                        raw = db.connection().connection.driver_connection
                        assert (raw.info.host, raw.info.port) == ('db.rota.test', relay.port)
                        assert db.scalar(text('SELECT 1')) == 1
                else:
                    with pytest.raises(database.DatabaseWriteTimeout):
                        with database.transaction(engine, deadline=started + budget) as db:
                            db.execute(text('SELECT 1'))
                elapsed = monotonic() - started
                assert engine.pool.checkedout() == 0
            finally:
                engine.dispose()
        accepted = (len(relay.sockets) - 1) // 2
    finally:
        relay.close()
    if budget > 2:
        # The silent host had its configured timeout, as without a deadline; then the next host answered.
        assert 2 - SLACK <= elapsed < budget, elapsed
        assert accepted == 1
    else:
        # The deadline ended the first host's attempt, and the next host was never tried.
        assert budget - SLACK <= elapsed <= budget + SLACK, elapsed
        assert accepted == 0


@pytest.mark.postgres
def test_a_stalled_first_connect_initialization_ends_at_the_deadline(pg):
    url = make_url(pg.settings.database_url)
    relay = Relay(url.host or '127.0.0.1', url.port or 5432)
    engine = _relayed_engine(pg, relay.port)
    stalled = []

    def stall_after_authentication(dbapi_connection, _record):
        # psycopg has connected and authenticated; SQLAlchemy's first-connect initialization queries the server next.
        stalled.append(dbapi_connection)
        relay.forwarding.clear()

    event.listen(engine.pool, 'connect', stall_after_authentication, insert=True)
    safety = Timer(5, relay.forwarding.set)  # a regression fails on the elapsed time below instead of hanging
    try:
        safety.start()
        started = monotonic()
        with pytest.raises(database.DatabaseWriteTimeout):
            with database.transaction(engine, deadline=started + 0.3) as db:
                db.execute(text('SELECT 1'))
        elapsed = monotonic() - started
        event.remove(engine.pool, 'connect', stall_after_authentication)
        assert elapsed <= 0.3 + SLACK, elapsed
        # The half-initialized connection was closed, never pooled, and its slot returned.
        assert [connection.closed for connection in stalled] == [True]
        assert (engine.pool.checkedout(), engine.pool.checkedin()) == (0, 0)
        relay.forwarding.set()
        with database.transaction(engine, deadline=monotonic() + 30) as db:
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
    initializing, release, results = Event(), Event(), []

    def stall_first_initialization(_dbapi_connection, _record):
        # The first connection's connect listeners, the dialect's initialization among them, run under SQLAlchemy's
        # first-connect mutex; this one stalls there, as an unanswered initialization query does.
        if not initializing.is_set():
            initializing.set()
            release.wait(5)  # a regression fails on the elapsed time below instead of hanging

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
        started = monotonic()
        with pytest.raises(database.DatabaseWriteTimeout):
            with database.transaction(engine, deadline=started + 0.3) as db:
                db.execute(text('SELECT 1'))
        elapsed = monotonic() - started
        assert not results, 'The first caller finished before the short one gave up'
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
    assert 0.3 - SLACK <= elapsed <= 0.3 + SLACK, elapsed


@pytest.mark.postgres
@pytest.mark.parametrize('stall', ['statement', 'commit', 'rollback'])
def test_a_server_that_stops_answering_after_checkout_ends_by_the_reply_deadline(pg, stall):
    url = make_url(pg.settings.database_url)
    relay = Relay(url.host or '127.0.0.1', url.port or 5432)
    engine = _relayed_engine(pg, relay.port)
    safety = Timer(5, relay.forwarding.set)  # a regression fails on the elapsed time below instead of hanging
    stalled, original = [], RuntimeError('the work failed')
    try:
        with database.transaction(engine, deadline=monotonic() + 30) as db:
            assert db.scalar(text('SELECT 1')) == 1  # a pooled connection, checked out without a stall below
        safety.start()
        started = monotonic()
        with pytest.raises((database.DatabaseWriteTimeout, RuntimeError)) as refused:
            with database.transaction(engine, deadline=started + 0.3) as db:
                db.execute(text('SELECT 1'))
                stalled.append(db.connection().connection.driver_connection)
                relay.forwarding.clear()
                if stall == 'statement':
                    db.execute(text('SELECT 2'))
                elif stall == 'rollback':
                    raise original
                # commit: the transaction ends here and waits for the server's reply to COMMIT.
        elapsed = monotonic() - started
        # The original error stays the caller's; an unanswered exchange ends as a timeout.
        assert refused.value is original if stall == 'rollback' else type(refused.value) is database.DatabaseWriteTimeout
        # At most one reply allowance past the deadline (rollback: past the moment it began, before the deadline).
        assert elapsed <= 0.3 + database._REPLY_ALLOWANCE + SLACK, elapsed
        # The silent connection was closed, never lent again; the pool serves the next request.
        assert [connection.closed for connection in stalled] == [True]
        assert engine.pool.checkedout() == 0
        relay.forwarding.set()
        with database.transaction(engine, deadline=monotonic() + 30) as db:
            assert db.scalar(text('SELECT 1')) == 1
            assert db.connection().connection.driver_connection is not stalled[0]
    finally:
        safety.cancel()
        engine.dispose()
        relay.close()


@pytest.mark.postgres
def test_an_unanswered_write_is_reported_as_unconfirmed_and_never_retried(pg):
    url = make_url(pg.settings.database_url)
    relay = Relay(url.host or '127.0.0.1', url.port or 5432)
    engine = _relayed_engine(pg, relay.port)
    safety = Timer(5, relay.forwarding.set)
    calls = []

    def write(db):
        calls.append(True)
        db.execute(text('SELECT 1'))
        relay.forwarding.clear()  # nothing more reaches the server, so whether the write committed is unknown here

    try:
        safety.start()
        started = monotonic()
        with pytest.raises(database.DatabaseWriteTimeout) as refused:
            database.retry_write(engine, write, deadline=started + 0.3, serialize=False)
        elapsed = monotonic() - started
    finally:
        safety.cancel()
        relay.forwarding.set()
        engine.dispose()
        relay.close()
    assert elapsed <= 0.3 + database._REPLY_ALLOWANCE + SLACK, elapsed
    # "Could not confirm whether this change was saved": the client confirms; the write is not repeated here.
    assert refused.value.code == s.COMMAND_WRITE_TIMEOUT and s.UNAVAILABLE_OUTCOME[refused.value.code] == 'unknown'
    assert calls == [True]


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
            started = monotonic()
            with pytest.raises((OperationalError, database.DatabaseWriteTimeout)) as refused:
                with database.transaction(engine, deadline=started + 0.3) as db:
                    # A rolled-back trial write, as a preparation pass makes, needs the held writer.
                    db.execute(text("UPDATE workspaces SET revision = revision WHERE id = 'none'"))
            elapsed = monotonic() - started
            holder.exec_driver_sql('ROLLBACK')
        assert 'locked' in str(refused.value) or type(refused.value) is database.DatabaseWriteTimeout, refused.value
        # The pooled connection keeps its configured busy limit for the next caller.
        with engine.connect() as again:
            assert again.exec_driver_sql('PRAGMA busy_timeout').scalar() == 10_000
    finally:
        engine.dispose()
    assert elapsed <= 0.3 + SLACK, elapsed


@pytest.mark.postgres
def test_a_read_without_its_own_statement_limit_keeps_the_servers(pg):
    # The server (here, through the connection's options) limits statements to 200 ms; long-statement engines set
    # no read limit of their own and leave it in place. A read's 30 s deadline must not lengthen it.
    url = make_url(pg.settings.database_url).update_query_dict({'options': '-c statement_timeout=200'})
    limited = url.render_as_string(hide_password=False)
    engine = database.make_engine(limited, settings=replace(pg.settings, database_url=limited), long_statements=True)
    try:
        started = monotonic()
        with pytest.raises(OperationalError) as refused:
            with database.transaction(engine, deadline=started + 30) as db:
                db.execute(text('SELECT pg_sleep(2)'))
        elapsed = monotonic() - started
        assert refused.value.orig.sqlstate == '57014', refused.value
        with database.transaction(engine) as db:
            assert db.scalar(text("SELECT current_setting('statement_timeout')")) == '200ms'
    finally:
        engine.dispose()
    assert elapsed < 1, elapsed


def _engine(h):
    return database.make_engine(h.settings.database_url, settings=h.settings)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_read_under_a_deadline_ends_by_it_and_keeps_its_connection(h):
    engine = _engine(h)
    postgres = engine.dialect.name == 'postgresql'
    slow = ('SELECT pg_sleep(5)' if postgres else
            'WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 30000000) SELECT count(*) FROM c')
    show = 'SELECT current_setting(\'lock_timeout\'), current_setting(\'statement_timeout\')' if postgres else 'SELECT 1'
    try:
        with database.transaction(engine) as db:
            configured = db.execute(text(show)).one()
        started = monotonic()
        with pytest.raises(OperationalError) as refused:
            with database.transaction(engine, deadline=started + 0.3) as db:
                db.execute(text(slow))
        elapsed = monotonic() - started
        assert 0.3 - SLACK <= elapsed <= 0.3 + SLACK, elapsed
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


def test_a_diagnostic_ends_by_the_deadline_and_never_starts_after_it():
    settings = Settings()
    assert database._settings_before(settings, None) is settings
    assert database._settings_before(settings, monotonic() - 0.01) is None
    bounded = database._settings_before(settings, monotonic() + 0.2)
    assert 0 < bounded.command_lock_diagnostic_timeout_ms <= 200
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
@pytest.mark.parametrize('failing', [Session, Connection], ids=['session_close', 'connection_close'])
def test_the_checkout_deadline_resets_even_when_cleanup_fails(h, monkeypatch, failing):
    engine = _engine(h)
    close = failing.close

    def close_then_fail(self):
        monkeypatch.setattr(failing, 'close', close)  # only the first close fails
        close(self)
        raise RuntimeError('close failed')

    def fail_to_clean_up():
        with pytest.raises(RuntimeError, match='close failed'):
            with database.transaction(engine, deadline=monotonic() + 30) as db:
                session = db
                db.execute(text('SELECT 1'))
        return database._checkout_deadline.get(), session.info

    try:
        monkeypatch.setattr(failing, 'close', close_then_fail)
        # A copied context, so a deadline left behind fails this test only, not later ones on this worker.
        left_behind, info = copy_context().run(fail_to_clean_up)
        assert left_behind is None
        assert info == {}
        assert engine.pool.checkedout() == 0
    finally:
        monkeypatch.setattr(failing, 'close', close)
        engine.dispose()
