"""once_a_minute leaves out one limiter DELETE and one activity write of each request, and nothing else."""
from datetime import timedelta

import pytest
from sqlalchemy import event, text

from apps.api import auth
from apps.api.db import request_database
from packages.domain import time as clock

from . import once_a_minute

DATABASES = ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)]
LIMITER = 'DELETE FROM rate_limits WHERE rate_limits.expires_at < ?'


@pytest.fixture
def requests(h, monkeypatch):
    """Two reads and a command, each sent when nothing is due and when both writes are: (all statements, the counted ones)."""
    monkeypatch.setattr(clock, '_offset', clock._offset)  # Moved below; this puts it back
    engine, at = h.app.state.engine, clock.now().replace(second=0, microsecond=0) + timedelta(minutes=2)
    send = {'read': lambda: h.get('coordinator', '/api/me'),
            'snapshot read': lambda: h.get('coordinator', '/api/calendar?start=2026-10-01&end=2026-11-01'),
            'command': lambda: h.command('coordinator', 'workspace.create', {'name': 'Synthetic', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'})}

    def measured(kind, due):
        nonlocal at
        at += timedelta(minutes=2)
        clock.pin_clock(at)
        send[kind]()  # Both writes are made here.
        clock.pin_clock(at + timedelta(seconds=61 if due else 1))
        every, counted = [], []
        listeners = [lambda *call, into=into: into.append(' '.join(call[2].split())) for into in (every, counted)]
        event.listen(engine, 'before_cursor_execute', listeners[0])
        once_a_minute.listen(engine, listeners[1])
        try:
            send[kind]()
        finally:
            once_a_minute.remove(engine, listeners[1])
            event.remove(engine, 'before_cursor_execute', listeners[0])
        return every, counted
    return measured


@pytest.mark.parametrize('h', DATABASES, indirect=True)
@pytest.mark.parametrize('kind', ['read', 'snapshot read', 'command'])
def test_a_request_counts_the_same_whether_the_writes_are_due_or_not(h, requests, kind):
    requests(kind, False)  # Warm caches, so that both measured requests do the same work.
    usual, counted = requests(kind, False)
    assert counted == usual
    every, counted = requests(kind, True)
    assert counted == usual and len(every) >= len(usual) + 14


@pytest.mark.parametrize('h', DATABASES, indirect=True)
def test_a_statement_planted_in_the_activity_write_is_counted(h, requests, monkeypatch):
    requests('read', False)
    usual, _ = requests('read', False)
    real = auth.session_activity.publish
    planted = {'doubled': lambda *args: (real(*args), real(*args)),
               'unknown': lambda connection, *args: (real(connection, *args), connection.execute(text('UPDATE identities SET disabled = disabled')))}
    for name, publish in planted.items():
        monkeypatch.setattr(auth.session_activity, 'publish', publish)
        every, counted = requests('read', True)
        assert len(counted) > len(usual), name
        extra = 'session_activity (session_id' if name == 'doubled' else 'UPDATE identities SET disabled'
        assert sum(extra in statement for statement in counted) == (2 if name == 'doubled' else 1), name


def counted(*requests):
    """What is counted when each list of statements is one request."""
    seen, watch = [], None
    watch = once_a_minute.Filter(lambda *call: seen.append(call[2]))
    for statements in requests:
        token = request_database.set(object())
        try:
            for statement in statements:
                watch(None, None, statement)
        finally:
            request_database.reset(token)
    watch.finish()
    return seen


@pytest.mark.parametrize('h', DATABASES, indirect=True)
def test_only_one_complete_write_of_each_kind_is_left_out(h, requests):
    requests('command', False)
    usual, _ = requests('command', False)
    due, _ = requests('command', True)
    assert counted(due) == usual and counted(due, due) == usual * 2  # Once in each request
    start = next(n for n, statement in enumerate(due) if any(lock[0].match(statement) for lock in once_a_minute.LOCK))
    store = next(n for n, statement in enumerate(due) if once_a_minute.STORE.match(statement))
    group = due[start:store + 1]
    # A second whole write, a second DELETE, and a write with a statement too many or too few
    assert len(counted(due + due)) > 2 * len(usual)
    limiter = next(statement for statement in due if once_a_minute.LIMITER.match(statement))
    assert counted([*due, limiter]) == [*usual, limiter]
    for changed in (due[:store] + ['UPDATE people SET display_name = ?'] + due[store:], due[:start + 2] + due[start + 3:], [*due[:store + 1]]):
        assert [statement for statement in counted(changed) if statement in group].count(due[store]) == 1
    assert 'UPDATE people SET display_name = ?' in counted(due[:store] + ['UPDATE people SET display_name = ?'] + due[store:])


def test_everything_outside_a_request_and_every_like_statement_is_counted():
    seen = []
    watch = once_a_minute.Filter(lambda *call: seen.append(call[2]))
    watch(None, None, LIMITER)
    assert seen == [LIMITER]
    others = ['DELETE FROM rate_limits', LIMITER + ' AND rate_limits.hits > ?', 'BEGIN IMMEDIATE', 'UPDATE sessions SET revoked=? WHERE sessions.id = ?',
              'INSERT INTO session_activity (session_id, policy_revision, last_active_at, expires_at) VALUES (?, ?, ?, ?)']
    assert counted(others) == others and counted([LIMITER, LIMITER]) == [LIMITER]
