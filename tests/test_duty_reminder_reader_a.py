"""Release A over a database: writes only the legacy shape, never reads reminder-bearing version JSON as consent and
never grants delivery. Every test here runs with the activation constant off, except one regression that flips it on
to prove minutes alone still deliver nothing and show as paused. None asserts a positive C path.

The retained B/C read model is tested without storage in tests/test_duty_reminder_retained_contract.py. Synthetic
inputs: tests/duty_reminder_retained_shapes.py. This module imports no later writer test (tests/test_duty_reminders.py
or its fixtures), so it extracts with A; the few helpers below are local copies for that reason."""
from copy import deepcopy
from datetime import timedelta
import json

import pytest
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import duty_reminders, pwa
from apps.worker import main as worker
from packages.contracts import duty_reminder_settings as contract, notification_audiences, schemas as s
from packages.domain.time import aware
from . import duty_reminder_retained_shapes as shapes
from .clock_support import freeze_clock

KIND = contract.EVENT_ID
P, V = m.NotificationPolicyVersion, m.NotificationPreferenceVersion
BASE = shapes.BASE
START, END = '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00'


def preferences(h, role='staff'):
    return h.get(role, '/api/me/notification-preferences')


def publish(h):
    created = h.shift(h.workspace(), START, END)
    return h.publish(created['workspace'])['publication_id'], created['shift_id']


def _switch(h, monkeypatch, active):
    """Flip the activation constant as a deploy would: new sessions, no in-process discovery position."""
    monkeypatch.setattr(notification_audiences, 'DUTY_REMINDERS_ACTIVE', active)
    duty_reminders._positions.clear()
    for role in list(h.clients):
        h.clients.pop(role).close()


def outbox(engine, key):
    with transaction(engine) as db:
        row = db.scalar(select(m.Outbox).where(m.Outbox.event_key == key))
        return row.state, row.revision, row.last_error


# Release A over a database holding older reminder-bearing version JSON.

def _append(engine, cls, department_id, actor_id, definition, *, identity_id=None):
    with transaction(engine, write=True) as db:
        latest = pwa.latest(db, cls, department_id, identity_id)
        row = cls(department_id=department_id, **({'identity_id': identity_id} if identity_id else {}),
                  previous_id=latest.id if latest else None, revision=latest.revision + 1 if latest else 1,
                  actor_id=actor_id, reason='Older reminder-bearing version', effective_from=m.now(),
                  definition=deepcopy(definition))
        db.add(row)
        db.flush()
        return row.id


def _latest(engine, cls, department_id, identity_id=None):
    with transaction(engine) as db:
        row = pwa.latest(db, cls, department_id, identity_id)
        return row.revision, deepcopy(row.definition)


def _rows(engine, cls, department_id):
    with transaction(engine) as db:
        return {row.id: deepcopy(row.definition) for row in db.scalars(select(cls).where(cls.department_id == department_id))}


def _quiet(value):
    """No reply, list, receipt, audit detail or history names the reminder or any reminder setting."""
    text = json.dumps(value, default=str)
    return KIND not in text and 'duty_reminder' not in text


def _evidence_quiet(engine, department_id, version_ids):
    """Receipts of notification commands, and the history snapshots and audit details of the versions A wrote."""
    with transaction(engine) as db:
        receipts = [row.result for row in db.scalars(select(m.CommandReceipt).where(
            m.CommandReceipt.department_id == department_id, m.CommandReceipt.command_kind.like('notification.%')))]
        snapshots = [row.snapshot for row in db.scalars(select(m.DefinitionHistory).where(
            m.DefinitionHistory.department_id == department_id, m.DefinitionHistory.object_id.in_(version_ids)))]
        audit = [row.detail for row in db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.department_id == department_id, m.AuditEvent.target_id.in_(version_ids)))]
    assert snapshots  # not vacuous
    return _quiet(receipts) and _quiet(snapshots) and _quiet(audit)


def test_a_writes_only_the_legacy_shape_and_never_reads_old_reminder_json_as_consent(h, monkeypatch):
    assert notification_audiences.DUTY_REMINDERS_ACTIVE is False
    dept, staff = h.seed['department_id'], h.seed['identities']['staff']
    engine = h.app.state.engine
    first = h.command('staff', 'notification.preferences.update', {'department_id': dept, **BASE,
        'reason': 'Reader save'}, revision=preferences(h)['revision'])
    base = _latest(engine, V, dept, staff)[1]
    older = _append(engine, V, dept, staff, shapes.legacy_with_reminder(base), identity_id=staff)
    history_before = _rows(engine, V, dept)

    # A never grants delivery: it reads no reminder minutes from version JSON, so nothing is opted in or due.
    with transaction(engine) as db:
        assert duty_reminders._opted_in(db) == {} and duty_reminders._leads(db, dept, [staff]) == {}
        assert duty_reminders.due_checks(db, m.now(), 10) == []

    # Ordinary saves and generic Undo, including Undo to the reminder-bearing version, write only the legacy shape.
    for kind, payload in (
            ('notification.preferences.update', {'detail': 'generic', 'reason': 'Ordinary save'}),
            ('notification.preferences.update', {'event_overrides': {'publication': 'on'}, 'reason': 'Older client'}),
            ('notification.preferences.update', {'event_overrides': {'publication': {'push': 'off'}},
                                                 'reason': 'Map without the reminder'}),
            ('notification.preferences.undo', {'version_id': older, 'reason': 'Undo to the reminder-bearing version'}),
            ('notification.preferences.undo', {'version_id': first['version_id'], 'reason': 'Undo to before'})):
        reply = h.command('staff', kind, {'department_id': dept, **payload}, revision=preferences(h)['revision'])
        assert _quiet(reply), kind
        definition = _latest(engine, V, dept, staff)[1]
        assert shapes.hidden(contract.PREFERENCE, definition) == {}, payload['reason']
    rows = _rows(engine, V, dept)
    assert {key: rows[key] for key in history_before} == history_before  # landed versions untouched
    written = [key for key in rows if key not in history_before]
    assert len(written) == 5 and all(shapes.hidden(contract.PREFERENCE, rows[key]) == {} for key in written)
    assert _evidence_quiet(engine, dept, written)

    # A writes no reminder setting, not even an off, and a client can never name a consent record.
    revision, before = _latest(engine, V, dept, staff)
    for payload, status, code in (({'duty_reminder_minutes': 45}, 409, 'DUTY_REMINDERS_INACTIVE'),
                                  ({'duty_reminder_minutes': None}, 409, 'DUTY_REMINDERS_INACTIVE'),
                                  ({'event_overrides': {KIND: {'push': 'off'}}}, 409, 'DUTY_REMINDERS_INACTIVE'),
                                  ({'duty_reminder_consent': {'state': 'on', 'revision': 9}}, 422, None)):
        refused = h.command('staff', 'notification.preferences.update', {'department_id': dept,
            'reason': 'Write a reminder', **payload}, revision=revision, status=status)
        if code:
            assert refused['error']['code'] == code
    stale = h.command('staff', 'notification.preferences.update', {'department_id': dept, 'detail': 'generic',
        'reason': 'Stale tab'}, revision=revision - 1, status=409)
    assert stale['error']['code'] == 'STALE_REVISION'
    assert _latest(engine, V, dept, staff) == (revision, before)

    # Safe projections: effective settings, status, history, receipts and audit name nothing hidden.
    assert _quiet(preferences(h)) and _quiet(h.get('staff', '/api/me/push'))
    assert _quiet(h.get('staff', '/api/me/notification-preferences/history'))

    # A newer reminder-bearing version is the latest one: A still reads no minutes as consent and discovers nothing.
    _append(engine, V, dept, staff, shapes.legacy_with_reminder(base), identity_id=staff)
    with transaction(engine) as db:
        assert duty_reminders._opted_in(db) == {} and duty_reminders._leads(db, dept, [staff]) == {}
        assert duty_reminders.due_checks(db, m.now(), 10) == []
    assert _quiet(preferences(h))

    # Regression: minutes alone deliver nothing even with the constant flipped on. Nothing is discovered or led, the
    # saved time shows as paused, never active, and the kept channels imply no consent.
    _switch(h, monkeypatch, True)
    with transaction(engine) as db:
        assert duty_reminders._opted_in(db) == {} and duty_reminders._leads(db, dept, [staff]) == {}
        assert duty_reminders.due_checks(db, m.now(), 10) == []
    shown = preferences(h)
    assert (shown['duty_reminder_minutes'], shown['paused_duty_reminder_minutes']) == (None, 30)
    assert shown['event_channels'][KIND] == {'push': 'on', 'email': 'off', 'urgency': 'normal'}


@pytest.mark.parametrize('limits', [None, shapes.DEFAULT_RANGE, {'minimum': 10, 'maximum': 60}],
                         ids=['range absent', 'explicit default range', 'custom range'])
def test_department_edits_and_undo_write_only_the_legacy_shape(h, limits):
    dept, admin = h.seed['department_id'], h.seed['identities']['admin']
    engine = h.app.state.engine
    ordinary = {'department_id': dept, 'push_enabled': True, 'lock_screen_detail': 'generic',
                'event_defaults': {'publication': {'push': 'on'}}}
    first = h.command('admin', 'notification.policy.update', {**ordinary, 'reason': 'Reader save'},
                      revision=preferences(h)['policy_revision'])
    older = _append(engine, P, dept, admin, shapes.legacy_policy_with_reminder(_latest(engine, P, dept)[1], limits))
    history_before = _rows(engine, P, dept)
    for kind, payload in (('notification.policy.update', {**ordinary, 'reason': 'Ordinary save'}),
                          ('notification.policy.update', {**ordinary, 'event_defaults': {}, 'reason': 'Empty map'}),
                          ('notification.policy.undo', {'department_id': dept, 'version_id': older,
                                                        'reason': 'Undo to the reminder-bearing version'}),
                          ('notification.policy.undo', {'department_id': dept, 'version_id': first['version_id'],
                                                        'reason': 'Undo to before'})):
        reply = h.command('admin', kind, payload, revision=preferences(h)['policy_revision'])
        assert _quiet(reply)
        assert shapes.hidden(contract.POLICY, _latest(engine, P, dept)[1]) == {}, payload['reason']
    rows = _rows(engine, P, dept)
    assert {key: rows[key] for key in history_before} == history_before
    assert _evidence_quiet(engine, dept, [key for key in rows if key not in history_before])
    refused = h.command('admin', 'notification.policy.update', {**ordinary, 'duty_reminder_range': {
        'minimum': 5, 'maximum': 15}, 'reason': 'Write a range'}, revision=preferences(h)['policy_revision'], status=409)
    assert refused['error']['code'] == 'DUTY_REMINDERS_INACTIVE'
    assert _quiet(h.get('admin', '/api/admin/notifications/policy'))
    assert _quiet(h.get('admin', '/api/admin/notifications/policy/history'))


def test_pending_work_is_read_but_never_discovered_delivered_or_retried(h, monkeypatch):
    dept, staff = h.seed['department_id'], h.seed['identities']['staff']
    engine = h.app.state.engine
    now = aware(START) - timedelta(minutes=30)
    freeze_clock(monkeypatch, lambda: now)
    pub, shift = publish(h)
    _append(engine, V, dept, staff, shapes.legacy_with_reminder({}), identity_id=staff)  # no earlier personal version
    key = duty_reminders.event_key(dept, staff, shift, aware(START))
    with transaction(engine, write=True) as db:
        db.add(m.Outbox(department_id=dept, kind=KIND, event_key=key, next_attempt_at=m.now(),
                        payload=shapes.c_pending_payload(pub, shift, aware(START).isoformat(), staff,
                                                         h.seed['people'][0], switches=m.delivery_switches(db, dept))))
        uncertain_key = 'email:' + m.uid()
        uncertain = m.Outbox(department_id=dept, kind='email', event_key=uncertain_key, state='failed',
                             last_error=contract.UNCONFIRMED, next_attempt_at=m.now(), payload={'event_id': KIND})
        db.add(uncertain)
        db.flush()
        uncertain_id = uncertain.id
    with transaction(engine) as db:
        assert duty_reminders.due_checks(db, now, 10) == []
    worker.dispatch_pending(engine)
    assert outbox(engine, key)[0] == 'superseded'
    with transaction(engine) as db:
        assert not db.scalar(select(func.count()).select_from(m.Notification).join(m.Outbox)
                             .where(m.Outbox.kind == KIND))
    state, revision, _ = outbox(engine, uncertain_key)
    refused = h.command('operator', 'outbox.retry', {'reason': 'Retry an uncertain reminder'}, uncertain_id,
                        revision, status=409)
    assert refused['error']['code'] == 'OUTBOX_STATE'
    assert outbox(engine, uncertain_key) == (state, revision, contract.UNCONFIRMED)
    assert s.DUTY_REMINDER_EVENT_ID == KIND
