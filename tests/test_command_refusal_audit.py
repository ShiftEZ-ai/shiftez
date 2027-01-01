"""Controls for a refused command's audit event: appended and settled within one deadline, the refusal always the reply.

The append retries only failures that saved nothing. One still unconfirmed is settled once by its stable event id in
the time left, under the same deadline: a stored event is never written again and an absent one is appended once.
One still unconfirmed at the deadline is counted for service health, logged with ids and codes only and never
reported as recorded. No step starts after the deadline and nothing is deferred past the reply.

Failures are simulated by raising from the session just before its commit, or by reporting an unconfirmed commit at
the append's boundary after running it or not. They show how the reply and the stored rows behave in each case; they
are not a lost network reply, and they prove nothing about time. The durability limit (an event unconfirmed at the
deadline is never appended later) is documented in services/command_refusals.py."""
from contextlib import contextmanager
import logging
import time
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from apps.api import commands, db as database, models as m
from apps.api.errors import Problem
from apps.api.services import command_refusals
from tests.test_planner_preview_writer import _cancel_the_trial_shift, _remember_deadlines
from . import once_a_minute

BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
REASON = 'Synthetic private reason'
DRIVER_TEXT = 'synthetic connection failure'


def _refusal(h):
    actor = SimpleNamespace(department_id=h.seed['department_id'], identity_id=h.seed['identities']['admin'])
    command = SimpleNamespace(kind='shift.action', target_id=None, payload={'action': 'cancel', 'reason': REASON})
    error = Problem(403, 'FORBIDDEN', 'Synthetic refusal')
    key = str(uuid4())
    ident = str(uuid5(NAMESPACE_URL, f"{actor.department_id}:{actor.identity_id}:{key}:"
                                     f"{commands.logged_command_kind(command.kind)}:{error.code}"))
    return (h.app.state.engine, actor, command, error, key, 'synthetic-correlation'), ident


def _events(h, ident=None, *, target=None):
    where = m.AuditEvent.id == ident if target is None else (
        (m.AuditEvent.action == 'command.refused') & (m.AuditEvent.target_id == target))
    with h.app.state.engine.connect() as connection:
        return connection.execute(select(m.AuditEvent.action, m.AuditEvent.detail).where(where)).all()


def _statements(engine, prefix='INSERT INTO AUDIT_EVENTS', marker=None):
    """Count statements sent to the database that start with ``prefix`` (and name ``marker``, if given)."""
    sent = []

    def count(_conn, _cursor, statement, parameters, *_):
        if statement.lstrip().upper().startswith(prefix) and (marker is None or marker in repr(parameters)):
            sent.append(statement)
    once_a_minute.listen(engine, count)
    return sent, lambda: once_a_minute.remove(engine, count)


def _failing(moment, failure, times=1):
    """Raise a fresh ``failure()`` ``times`` times from the session's ``moment`` event ('before_commit': nothing
    saved). A simulation only: no reply is lost on the way back from the database."""
    armed = [times]

    def fail(_session):
        if armed[0]:
            armed[0] -= 1
            raise failure()
    event.listen(Session, moment, fail)
    return lambda: event.remove(Session, moment, fail)


def _transient_failure():
    original = Exception(DRIVER_TEXT)
    original.sqlstate = '08006'
    return OperationalError('COMMIT', {}, original)


def _unexpected_fault():
    return RuntimeError('synthetic fault')


def _appends(monkeypatch, *, first=None):
    """Record the deadline of each append and settlement. ``first``: 'saved' runs the first append and then reports
    its commit unconfirmed; 'not-saved' reports it unconfirmed without running it."""
    used, liveness_write = [], command_refusals.liveness_write

    def append(engine, operation, **kwargs):
        used.append(kwargs.get('deadline'))
        if first is not None and len(used) == 1:
            if first == 'saved':
                liveness_write(engine, operation, **kwargs)
            raise database.DatabaseCommitUnconfirmed()
        return liveness_write(engine, operation, **kwargs)
    monkeypatch.setattr(command_refusals, 'liveness_write', append)
    return used


@contextmanager
def _a_reply():
    """Stand in for an HTTP request, collecting any step deferred until after its reply (there must be none)."""
    deferred = []
    scope = database.request_database.set(database.RequestDatabase(
        lambda step, *args, **kwargs: deferred.append(step)))
    try:
        yield deferred
    finally:
        database.request_database.reset(scope)


def _clean(records):
    logged = repr([vars(record) for record in records])
    return REASON not in logged and DRIVER_TEXT not in logged and 'synthetic fault' not in logged


@BOTH
def test_a_duplicate_append_of_the_same_refusal_stores_one_minimal_event(h):
    args, ident = _refusal(h)
    sent, stop_counting = _statements(h.app.state.engine)
    try:
        with _a_reply() as deferred:
            assert command_refusals.record_refusal(*args) is True
            assert command_refusals.record_refusal(*args) is True
    finally:
        stop_counting()
    # Both appends reach the database and are confirmed; the stable id keeps one event and nothing is deferred.
    assert len(sent) == 2, sent
    assert deferred == []
    (action, detail), = _events(h, ident)
    assert action == 'command.refused'
    assert detail['error_code'] == 'FORBIDDEN'
    assert detail['command_kind'] == commands.logged_command_kind('shift.action')
    assert REASON not in repr(detail)


@BOTH
def test_early_invite_refusal_keeps_only_known_roles_and_no_submitted_label(h):
    response = h.command('staff', 'account.invite', {
        'display_name': 'Synthetic private name', 'email': 'private@example.test',
        'username': 'private', 'roles': ['auditor', 'Synthetic private role', {}], 'reason': REASON,
    }, status=403)
    assert response['error']['code'] == 'FORBIDDEN'
    with database.transaction(h.app.state.engine) as db:
        event = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.correlation_id == response['correlation_id'], m.AuditEvent.action == 'command.refused')).one()
        assert event.outcome == 'denied' and event.detail['error_code'] == 'FORBIDDEN'
        assert event.detail['roles'] == ['auditor'] and 'target_label' not in event.detail
        assert 'Synthetic private' not in repr(event.detail)
        event_id = event.id
    projected = h.get('auditor', f'/api/audit/{event_id}')
    assert projected['outcome'] == 'denied' and 'Synthetic private' not in repr(projected)


@BOTH
def test_a_legacy_refusal_actor_without_envelope_fields_still_writes(h):
    args, ident = _refusal(h)
    assert command_refusals.record_refusal(*args) is True
    with database.transaction(h.app.state.engine) as db:
        event = db.scalar(select(m.AuditEvent).where(m.AuditEvent.id == ident))
    assert (event.action, event.target_type, event.target_id, event.outcome) == (
        'command.refused', 'command', None, 'denied')
    assert (event.organisation_id, event.impersonator_id, event.support_grant_id, event.schema_version) == (
        None, None, None, 1)


@BOTH
def test_a_failure_that_saved_nothing_is_retried_within_the_deadline_and_stored_once(h, monkeypatch):
    args, ident = _refusal(h)
    used = _appends(monkeypatch)
    sent, stop_counting = _statements(h.app.state.engine)
    stop_failing = _failing('before_commit', _transient_failure)
    try:
        with _a_reply() as deferred:
            assert command_refusals.record_refusal(*args) is True
    finally:
        stop_failing()
        stop_counting()
    # One bounded append whose retry is the second insert; no settlement is needed.
    assert len(used) == 1 and used[0] is not None, used
    assert (len(sent), deferred) == (2, []), sent
    assert len(_events(h, ident)) == 1


@BOTH
@pytest.mark.parametrize('first', ['saved', 'not-saved', 'unexpected-fault'])
def test_an_unconfirmed_append_is_settled_by_its_event_id_within_the_same_deadline(h, monkeypatch, caplog, first):
    args, ident = _refusal(h)
    used = _appends(monkeypatch, first=None if first == 'unexpected-fault' else first)
    sent, stop_counting = _statements(h.app.state.engine)
    stop_failing = _failing('before_commit', _unexpected_fault) if first == 'unexpected-fault' else lambda: None
    try:
        with caplog.at_level(logging.INFO, logger=command_refusals.__name__), _a_reply() as deferred:
            # Never raises: the refusal stays the reply.
            assert command_refusals.record_refusal(*args) is True
    finally:
        stop_failing()
        stop_counting()
    # The append and its one settlement share one deadline, fixed before the first (no request gave one here), and
    # nothing is left for after the reply.
    assert len(used) == 2 and used[0] is not None and used[1] is used[0], used
    assert deferred == []
    # Saved: the settlement finds the event and writes nothing. Otherwise it appends it once.
    assert len(sent) == {'saved': 1, 'not-saved': 1, 'unexpected-fault': 2}[first], sent
    assert len(_events(h, ident)) == 1
    settled, = [record for record in caplog.records if record.getMessage() == 'command_refusal_audit_settled']
    assert settled.outcome == ('confirmed' if first == 'saved' else 'appended')
    assert _clean(caplog.records)


@BOTH
def test_a_refusal_event_unconfirmed_at_the_deadline_is_counted_and_never_reported_as_recorded(h, monkeypatch,
                                                                                               caplog):
    args, ident = _refusal(h)
    before = database.operational_faults(h.app.state.engine).get(command_refusals.UNCONFIRMED, 0)
    used = _appends(monkeypatch)
    sent, stop_counting = _statements(h.app.state.engine)
    stop_failing = _failing('before_commit', _transient_failure, times=10)
    try:
        with caplog.at_level(logging.INFO, logger=command_refusals.__name__), _a_reply() as deferred:
            assert command_refusals.record_refusal(*args) is False
    finally:
        stop_failing()
        stop_counting()
    # The append's attempts that saved nothing, then one settlement, all under one deadline; nothing is deferred.
    assert len(used) == 2 and used[1] is used[0], used
    assert deferred == []
    assert len(sent) == 3 + 1, sent
    assert _events(h, ident) == []
    assert database.operational_faults(h.app.state.engine)[command_refusals.UNCONFIRMED] == before + 1
    unconfirmed, = [record for record in caplog.records if record.getMessage() == command_refusals.UNCONFIRMED]
    assert (unconfirmed.audit_event_id, unconfirmed.error_code, unconfirmed.settle_error_code) == (
        ident, '08006', '08006')
    assert _clean(caplog.records)


@BOTH
def test_no_audit_step_starts_after_the_deadline(h):
    args, ident = _refusal(h)
    before = database.operational_faults(h.app.state.engine).get(command_refusals.UNCONFIRMED, 0)
    sent, stop_counting = _statements(h.app.state.engine, prefix='')
    passed = time.monotonic() - 1
    try:
        with _a_reply() as deferred:
            assert command_refusals.record_refusal(*args, deadline=passed) is False
    finally:
        stop_counting()
    # Neither the append nor its settlement sends a statement once the deadline has passed, and nothing is deferred.
    assert (sent, deferred) == ([], [])
    assert _events(h, ident) == []
    assert database.operational_faults(h.app.state.engine)[command_refusals.UNCONFIRMED] == before + 1


@BOTH
def test_a_staged_refusal_is_audited_within_the_request_deadline_and_once_per_key(h, monkeypatch):
    workspace, command = _cancel_the_trial_shift(h)
    signed_in = h.client('staff')
    requested, _ = _remember_deadlines(monkeypatch)
    used = _appends(monkeypatch)
    key = str(uuid4())
    for _ in range(2):
        response = signed_in.post('/api/commands', json=command, headers={'idempotency-key': key})
        assert response.status_code == 403, response.text
    assert requested and all(deadline is not None for deadline in requested), 'the command was not staged'
    # One append per request, each under that request's own deadline; both confirmed, so nothing is settled.
    assert len(used) == 2 and all(any(deadline is given for given in requested) for deadline in used), used
    details = [detail for _, detail in _events(h, target=workspace['id'])]
    assert len(details) == 1, details
    assert command['payload']['reason'] not in repr(details[0])


@BOTH
@pytest.mark.parametrize('first', ['saved', 'not-saved'])
def test_an_unconfirmed_refusal_audit_is_settled_within_the_request_deadline(h, monkeypatch, first):
    workspace, command = _cancel_the_trial_shift(h)
    signed_in = h.client('staff')
    requested, _ = _remember_deadlines(monkeypatch)
    used = _appends(monkeypatch, first=first)
    sent, stop_counting = _statements(h.app.state.engine, marker=workspace['id'])
    try:
        response = signed_in.post('/api/commands', json=command, headers={'idempotency-key': str(uuid4())})
    finally:
        stop_counting()
    # The refusal is the reply, never the audit's unconfirmed commit.
    assert response.status_code == 403, response.text
    # The append and its settlement both ran under the request's own deadline.
    assert len(used) == 2 and any(used[0] is given for given in requested) and used[1] is used[0], used
    # Saved: the request's append is the only insert (the settlement finds the event). Not saved: the settlement's.
    assert len(sent) == 1, sent
    details = [detail for _, detail in _events(h, target=workspace['id'])]
    assert len(details) == 1, details
    assert command['payload']['reason'] not in repr(details[0])
