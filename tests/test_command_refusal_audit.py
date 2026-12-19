"""Controls for a refused command's audit event while bounding it by the request deadline stays blocked.

No supported store keeps durable evidence for a deferred append within the same budget (the outbox is in the same
database, behind the same deadline), so the append keeps its normal handling: it runs outside the request deadline,
each failure reaches the caller and it is never retried here. Nothing repairs a missing event automatically.

The failures below are simulated by raising from the session just before or just after its commit. They show how the
caller and the stored rows behave in each case; they are not a lost network reply, and they prove nothing about time.
A duplicate append (the same event id again) and a manual repair (look the id up, append only if it is absent) are
separate controls."""
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from apps.api import commands, models as m
from apps.api.errors import Problem
from apps.api.services import command_refusals
from tests.test_planner_preview_writer import _cancel_the_trial_shift, _remember_deadlines

BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
REASON = 'Synthetic private reason'


def _refusal(h):
    actor = SimpleNamespace(department_id=h.seed['department_id'], identity_id=h.seed['identities']['admin'])
    command = SimpleNamespace(kind='shift.action', target_id=None, payload={'action': 'cancel', 'reason': REASON})
    error = Problem(403, 'FORBIDDEN', 'Synthetic refusal')
    key = str(uuid4())
    ident = str(uuid5(NAMESPACE_URL, f"{actor.department_id}:{actor.identity_id}:{key}:"
                                     f"{commands.logged_command_kind(command.kind)}:{error.code}"))
    return (h.app.state.engine, actor, command, error, key, 'synthetic-correlation'), ident


def _events(h, ident):
    with h.app.state.engine.connect() as connection:
        return connection.execute(select(m.AuditEvent.action, m.AuditEvent.detail).where(m.AuditEvent.id == ident)).all()


def _inserts(engine):
    """Count audit appends sent to the database."""
    sent = []

    def count(_conn, _cursor, statement, *_):
        if statement.lstrip().upper().startswith('INSERT INTO AUDIT_EVENTS'):
            sent.append(statement)
    event.listen(engine, 'before_cursor_execute', count)
    return sent, lambda: event.remove(engine, 'before_cursor_execute', count)


def _failing(moment, failure):
    """Raise ``failure`` once, from the session's ``moment`` event: 'before_commit' (nothing saved) or 'after_commit'
    (saved). A simulation only: no reply is lost on the way back from the database."""
    armed = [True]

    def fail(_session):
        if armed[0]:
            armed[0] = False
            raise failure
    event.listen(Session, moment, fail)
    return lambda: event.remove(Session, moment, fail)


def _transient_failure():
    original = Exception('synthetic connection failure')
    original.sqlstate = '08006'
    return OperationalError('COMMIT', {}, original)


def _repair_by_id(h, args, ident):
    """The manual repair: look the event up by its id and append it only if it is absent. Returns whether it
    appended. An operator runs it; nothing runs it automatically."""
    if _events(h, ident):
        return False
    command_refusals.record_refusal(*args)
    return True


@BOTH
def test_a_duplicate_append_of_the_same_refusal_stores_one_minimal_event(h):
    args, ident = _refusal(h)
    sent, stop_counting = _inserts(h.app.state.engine)
    try:
        command_refusals.record_refusal(*args)
        command_refusals.record_refusal(*args)
    finally:
        stop_counting()
    # Both appends reach the database; the stable id keeps one event.
    assert len(sent) == 2, sent
    (action, detail), = _events(h, ident)
    assert action == 'command.refused'
    assert detail['error_code'] == 'FORBIDDEN' and detail['command_kind'] == commands.logged_command_kind('shift.action')
    assert REASON not in repr(detail)


@BOTH
@pytest.mark.parametrize('moment, saved', [('before_commit', False), ('after_commit', True)])
def test_a_simulated_failure_before_or_after_commit_reaches_the_caller_after_one_append(h, moment, saved):
    args, ident = _refusal(h)
    sent, stop_counting = _inserts(h.app.state.engine)
    stop_failing = _failing(moment, _transient_failure())
    try:
        with pytest.raises(OperationalError):
            command_refusals.record_refusal(*args)
    finally:
        stop_failing()
        stop_counting()
    assert len(sent) == 1, 'the append was retried'
    # The caller cannot tell the two apart; only a lookup by the event id can.
    assert len(_events(h, ident)) == int(saved)


@BOTH
@pytest.mark.parametrize('moment, saved', [('before_commit', False), ('after_commit', True)])
def test_a_manual_repair_appends_only_an_event_that_is_absent(h, moment, saved):
    args, ident = _refusal(h)
    stop_failing = _failing(moment, _transient_failure())
    try:
        with pytest.raises(OperationalError):
            command_refusals.record_refusal(*args)
    finally:
        stop_failing()
    sent, stop_counting = _inserts(h.app.state.engine)
    try:
        appended = _repair_by_id(h, args, ident)
    finally:
        stop_counting()
    # Present: the repair sends nothing. Absent: it appends once.
    assert (appended, len(sent)) == (not saved, int(not saved)), (appended, sent)
    assert len(_events(h, ident)) == 1


@BOTH
def test_an_unexpected_fault_in_the_append_is_never_swallowed(h):
    args, ident = _refusal(h)
    stop_failing = _failing('before_commit', RuntimeError('synthetic fault'))
    try:
        with pytest.raises(RuntimeError, match='synthetic fault'):
            command_refusals.record_refusal(*args)
    finally:
        stop_failing()
    assert _events(h, ident) == []


@BOTH
def test_a_staged_refusal_is_audited_outside_the_request_deadline_and_once_per_key(h, monkeypatch):
    workspace, command = _cancel_the_trial_shift(h)
    signed_in = h.client('staff')
    requested, used = _remember_deadlines(monkeypatch, command_refusals)
    key = str(uuid4())
    for _ in range(2):
        response = signed_in.post('/api/commands', json=command, headers={'idempotency-key': key})
        assert response.status_code == 403, response.text
    assert requested and all(deadline is not None for deadline in requested), 'the command was not staged'
    assert used == [None, None], 'the refusal audit ran under the request deadline, which is blocked'
    with h.app.state.engine.connect() as connection:
        details = connection.execute(select(m.AuditEvent.detail).where(
            m.AuditEvent.action == 'command.refused', m.AuditEvent.target_id == workspace['id'])).scalars().all()
    assert len(details) == 1, details
    assert command['payload']['reason'] not in repr(details[0])
