"""A request deadline bounds every connection checkout: pool wait, connection startup and health check."""
from contextlib import ExitStack
from contextvars import copy_context
from dataclasses import replace
import inspect
import selectors
import socket
from threading import Event, Thread, Timer, current_thread
from time import monotonic, sleep

import psycopg
import psycopg.types.string
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy import event, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout
from sqlalchemy.orm import Session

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
    Returns each test lookup's name and the thread that made it."""
    real, lookups = socket.getaddrinfo, []

    def getaddrinfo(host, port, *args, **kwargs):
        if not str(host).endswith('.rota.test'):
            return real(host, port, *args, **kwargs)
        lookups.append((host, current_thread().name))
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
    assert thread.startswith('rota-db-resolve') is bounded, thread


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
    # One lookup, off the request's thread, which ends once the resolver answers; nothing retries it.
    assert [(name, thread.startswith('rota-db-resolve')) for name, thread in lookups] == [('stalled.rota.test', True)]
    assert finished.wait(5)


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
    assert [(name, thread.startswith('rota-db-resolve')) for name, thread in lookups] == [('db.rota.test', True)]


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
def test_no_read_statement_starts_after_the_deadline(h):
    engine = _engine(h)
    try:
        with pytest.raises(database.DatabaseWriteTimeout):
            with database.transaction(engine, deadline=monotonic() + 0.1) as db:
                db.execute(text('SELECT 1'))
                sleep(0.15)
                db.execute(text('SELECT 1'))
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


@pytest.mark.postgres
def test_an_expired_read_starts_no_diagnostic_and_keeps_its_timeout(pg):
    engine = _engine(pg)
    statements, checkouts = [], []

    def statement(*args):
        statements.append(args[2])

    def checkout(*_):
        checkouts.append(True)

    original = database.DatabaseWriteTimeout()
    try:
        with pytest.raises(database.DatabaseWriteTimeout) as refused:
            with database.transaction(engine, deadline=monotonic() + 0.1) as db:
                db.execute(text('SELECT 1'))
                sleep(0.15)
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
