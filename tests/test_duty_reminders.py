"""Personal published duty reminders use synthetic assignments, fake push and fake mail delivery."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
import json
from threading import Barrier, Event
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import event as sql_event, func, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import duty_reminders, notifications, pwa, pwa_transport
from apps.worker import cover_alerts, email_delivery, main as worker, push_delivery
from packages.contracts import duty_reminder_settings as reminder_store, notification_audiences, schemas as s
from packages.domain.time import aware
from . import duty_reminder_retained_shapes as retained_shapes
from .clock_support import freeze_clock
from .governance_support import identity
from .test_cover_lead_alerts import reopen
from .test_organisation_isolation import second_organisation
from .test_published_operational import update_duty
from .test_pwa_push import claims, decrypt, ready, subscribe  # noqa: F401


KIND = s.DUTY_REMINDER_EVENT_ID
START = '2026-10-06T08:00:00+02:00'
END = '2026-10-06T12:00:00+02:00'
CURRENT_TAB = {s.NOTICE_KINDS_HEADER: KIND}
REMINDER_FIELDS = {'duty_reminder_minutes', 'duty_reminder_range', 'paused_duty_reminder_minutes'}
RELEASE_C_PENDING = pytest.mark.xfail(
    strict=True,
    reason='Release C acceptance evidence: minutes-only version JSON fails closed until the integrated per-setting consent store lands (#3860)',
)


@pytest.fixture
def active(monkeypatch):
    """The writer activation is a separate release; these tests prove the reader-first code behind it."""
    monkeypatch.setattr(notification_audiences, 'DUTY_REMINDERS_ACTIVE', True)


def read(h, role, path, status=200, *, current=True):
    response = h.client(role).get(path, headers=CURRENT_TAB if current else {})
    assert response.status_code == status, response.text
    return response.json()


def preferences(h, role='staff'):
    return h.get(role, '/api/me/notification-preferences')


def choose(h, minutes, *, role='staff', status=200, **other):
    return h.command(role, 'notification.preferences.update', {'department_id': h.seed['department_id'],
        'duty_reminder_minutes': minutes, 'reason': 'Choose my reminder', **other},
        revision=preferences(h, role)['revision'], status=status)


def limits(h, low, high, *, status=200, role='admin', detail='event_date'):
    return h.command(role, 'notification.policy.update', {'department_id': h.seed['department_id'],
        'duty_reminder_range': {'minimum': low, 'maximum': high}, 'push_enabled': True,
        'lock_screen_detail': detail, 'reason': 'Set reminder limits'},
        revision=h.get('staff', '/api/me/notification-preferences')['policy_revision'], status=status)


def notes(h, role='staff', *, current=True):
    return read(h, role, f'/api/notifications?kind={KIND}', current=current)['notifications']


def publish(h, duty_start=START, duty_end=END, people=None, **period):
    created = h.shift(h.workspace(**period), duty_start, duty_end, people=people)
    return h.publish(created['workspace'])['publication_id'], created['shift_id']


def outbox(engine, key):
    with transaction(engine) as db:
        row = db.scalar(select(m.Outbox).where(m.Outbox.event_key == key))
        return row.state, row.revision, row.last_error


@contextmanager
def statements(engine):
    seen = []

    def record(conn, cursor, statement, *args):
        seen.append(statement)
    sql_event.listen(engine, 'before_cursor_execute', record)
    try:
        yield seen
    finally:
        sql_event.remove(engine, 'before_cursor_execute', record)


def cancel_published_duty(h, pub):
    draft = h.workspace(base=pub)
    [clone] = h.detail(draft)['shifts']
    draft = h.command('coordinator', 'shift.action', {'workspace_id': draft['id'], 'shift_ids': [clone['id']],
        'action': 'cancel', 'reason': 'Cancel the duty'}, revision=draft['revision'])['workspace']
    return h.publish(draft)['publication_id']


def test_reader_first_keeps_the_previous_format_hides_opt_in_and_produces_no_reminders(h, monkeypatch):
    assert notification_audiences.DUTY_REMINDERS_ACTIVE is False
    dept, staff = h.seed['department_id'], h.seed['identities']['staff']
    engine = h.app.state.engine
    now = aware(START) - timedelta(minutes=30)
    freeze_clock(monkeypatch, lambda: now)
    shown = preferences(h)
    assert not REMINDER_FIELDS & set(shown) and KIND not in {event['id'] for event in shown['events']}
    status = h.get('staff', '/api/me/push')
    assert KIND not in status['policy']['events'] and 'duty_reminder_range' not in status['policy']
    assert 'duty_reminder_range' not in h.get('admin', '/api/admin/notifications/policy')['policy']
    choose(h, 30, status=409)
    limits(h, 10, 60, status=409)

    # Predecessor and current clients: ordinary saves, initial defaults and Undo. A stale tab that names the hidden
    # event is refused whole rather than having part of its change silently dropped.
    old_defaults = {event['id']: {'push': 'on'} for event in s.PWA_NOTIFICATION_EVENTS if event['id'] != KIND}
    policy_save = {'department_id': dept, 'push_enabled': True, 'lock_screen_detail': 'generic',
                   'event_defaults': old_defaults, 'reason': 'Ordinary policy save'}
    refused = h.command('admin', 'notification.policy.update', {**policy_save, 'event_defaults': {
        **old_defaults, KIND: {'push': 'on'}}}, revision=preferences(h)['policy_revision'], status=409)
    assert refused['error']['code'] == 'DUTY_REMINDERS_INACTIVE'
    h.command('admin', 'notification.policy.update', policy_save, revision=preferences(h)['policy_revision'])
    first = h.command('staff', 'notification.preferences.update', {'department_id': dept,
        'event_overrides': {'publication': {'push': 'off'}}, 'detail': 'generic', 'reason': 'Older client saves'},
        revision=preferences(h)['revision'])
    refused = h.command('staff', 'notification.preferences.update', {'department_id': dept, 'duty_reminder_minutes': None,
        'event_overrides': {KIND: {'push': 'on'}}, 'reason': 'Stale tab'}, revision=preferences(h)['revision'], status=409)
    assert refused['error']['code'] == 'DUTY_REMINDERS_INACTIVE'
    # The reader writes no reminder setting at all, not even an off (B is the first release that may revoke).
    refused = h.command('staff', 'notification.preferences.update', {'department_id': dept,
        'duty_reminder_minutes': None, 'reason': 'Current client clears nothing'}, revision=preferences(h)['revision'],
        status=409)
    assert refused['error']['code'] == 'DUTY_REMINDERS_INACTIVE'
    h.command('staff', 'notification.preferences.undo', {'department_id': dept, 'version_id': first['version_id'],
        'reason': 'Undo'}, revision=preferences(h)['revision'])

    policy_fields = set(s.NotificationPolicy.model_fields) - {'duty_reminder_range'}
    preference_fields = set(s.NotificationPreferences.model_fields) - {'duty_reminder_minutes'}
    events = set(s.PWA_EVENT_IDS) - {KIND}
    with transaction(engine) as db:
        for row in db.scalars(select(m.NotificationPolicyVersion).where(m.NotificationPolicyVersion.department_id == dept)):
            assert set(row.definition) <= policy_fields and set(row.definition.get('event_defaults', {})) <= events
        rows = list(db.scalars(select(m.NotificationPreferenceVersion).where(
            m.NotificationPreferenceVersion.department_id == dept)))
        assert len(rows) == 3  # initial, older client, Undo
        for row in rows:
            assert set(row.definition) <= preference_fields and set(row.definition.get('event_overrides', {})) <= events

    # Retained records from an activated release, then rolled back to this reader.
    pub, shift = publish(h)
    with transaction(engine, write=True) as db:
        latest = pwa.latest(db, m.NotificationPreferenceVersion, dept, staff)
        retained = m.NotificationPreferenceVersion(department_id=dept, identity_id=staff, previous_id=latest.id,
            revision=latest.revision + 1, actor_id=staff, reason='Retained activated choice', effective_from=m.now(),
            definition={**latest.definition, 'duty_reminder_minutes': 30, 'event_overrides': {
                **latest.definition['event_overrides'], KIND: {'push': 'on', 'email': 'off', 'urgency': 'normal'}}})
        db.add(retained)
        key = duty_reminders.event_key(dept, staff, shift, aware(START))
        db.add(m.Outbox(department_id=dept, kind=KIND, event_key=key, next_attempt_at=m.now(), payload={
            'publication_id': pub, 'shift_id': shift, 'duty_start': aware(START).isoformat(), 'lead_minutes': 30,
            'recipient_id': staff, 'person_id': h.seed['people'][0], 'delivery_at_enqueue': m.delivery_switches(db, dept)}))
        db.flush()
        retained_id = retained.id
    assert not REMINDER_FIELDS & set(preferences(h))
    with transaction(engine) as db, statements(engine) as seen:
        assert duty_reminders.due_checks(db, now, 10) == []
    assert seen == []
    worker.dispatch_pending(engine)
    with transaction(engine) as db:
        assert db.scalar(select(func.count()).select_from(m.Outbox).where(m.Outbox.kind == KIND)) == 1
        assert not db.scalar(select(func.count()).select_from(m.Notification).join(m.Outbox).where(m.Outbox.kind == KIND))
    assert outbox(engine, key)[0] == 'superseded'
    # Ordinary saves and generic Undo, including Undo to the reminder-bearing version, write only the legacy shape:
    # nothing is carried from older reminder-bearing JSON, and landed versions stay untouched.
    landed = stored(engine, m.NotificationPreferenceVersion)
    assert set(retained_shapes.hidden(reminder_store.PREFERENCE, landed[retained_id][1])) == {
        'duty_reminder_minutes', 'event_overrides'}
    for kind, payload in (('notification.preferences.update', {'detail': 'generic', 'reason': 'Ordinary save'}),
                          ('notification.preferences.undo', {'version_id': retained_id, 'reason': 'Restore'}),
                          ('notification.preferences.undo', {'version_id': first['version_id'], 'reason': 'Undo'})):
        reply = h.command('staff', kind, {'department_id': dept, **payload}, revision=preferences(h)['revision'])
        assert KIND not in json.dumps(reply)
        with transaction(engine) as db:
            latest = pwa.latest(db, m.NotificationPreferenceVersion, dept, staff)
            assert retained_shapes.hidden(reminder_store.PREFERENCE, latest.definition) == {}, payload['reason']
    now_rows = stored(engine, m.NotificationPreferenceVersion)
    assert {key: now_rows[key] for key in landed} == landed
    assert not REMINDER_FIELDS & set(preferences(h)) and KIND not in preferences(h)['event_channels']


def test_staff_cannot_undo_another_users_notification_preferences(h):
    dept = h.seed['department_id']
    saved = h.command('staff', 'notification.preferences.update', {'department_id': dept,
        'event_overrides': {'publication': {'push': 'off'}}, 'detail': 'generic',
        'reason': 'Update own notification preferences'}, revision=preferences(h)['revision'])
    identity(h, 'second-staff', ['staff'], h.seed['people'][1])
    before_revision = preferences(h, 'second-staff')['revision']
    h.command('second-staff', 'notification.preferences.undo', {'department_id': dept,
        'version_id': saved['version_id'], 'reason': 'Attempt cross-user undo'},
        revision=before_revision, status=404)
    assert preferences(h, 'second-staff')['revision'] == before_revision


@RELEASE_C_PENDING
@pytest.mark.usefixtures('active')
def test_opt_in_range_is_versioned_personal_and_checked_on_undo(h):
    assert preferences(h)['duty_reminder_minutes'] is None
    limits(h, 20, 10, status=422)
    limits(h, 1, s.DUTY_REMINDER_LIMITS['maximum'] + 1, status=422)
    limits(h, 10, 60, role='staff', status=403)
    limits(h, 10, 60)
    assert preferences(h)['duty_reminder_range'] == {'minimum': 10, 'maximum': 60}
    for value in (0, True, 9, 61, '30', 30.5, [10, 30]):
        choose(h, value, status=422)
    choose(h, 30, role='coordinator', status=403)
    choose(h, 10, status=404, department_id=m.uid())
    saved = choose(h, 10)
    assert h.get('staff', '/api/me/push')['preferences']['duty_reminder_minutes'] == 10
    identity(h, 'second-staff', ['staff'], h.seed['people'][1])
    assert preferences(h, 'second-staff')['duty_reminder_minutes'] is None
    choose(h, 60)
    h.command('staff', 'notification.preferences.update', {'department_id': h.seed['department_id'],
        'detail': 'generic', 'reason': 'Older client changes detail'}, revision=3)
    assert preferences(h)['duty_reminder_minutes'] == 60
    limits(h, 20, 45)
    assert preferences(h)['duty_reminder_minutes'] is None
    assert preferences(h)['paused_duty_reminder_minutes'] == 60
    undo = {'department_id': h.seed['department_id'], 'version_id': saved['version_id'], 'reason': 'Undo'}
    h.command('second-staff', 'notification.preferences.undo', undo, revision=1, status=404)
    # Undo restores other choices but never a reminder: the paused 60 stays, the restored 10 never returns.
    h.command('staff', 'notification.preferences.undo', undo, revision=4)
    assert (preferences(h)['duty_reminder_minutes'], preferences(h)['paused_duty_reminder_minutes']) == (None, 60)
    choose(h, None)


@RELEASE_C_PENDING
@pytest.mark.usefixtures('active')
@pytest.mark.parametrize('detail', ['generic', 'event', 'event_date'])
def test_elapsed_time_privacy_target_and_duplicate_suppression(ready, monkeypatch, detail):
    h = ready
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = 'Europe/Paris'
    # Second occurrence of 02:30 across the autumn transition.
    start = '2026-10-25T02:30:00+01:00'
    now = aware(start) - timedelta(minutes=61)
    freeze_clock(monkeypatch, lambda: now)
    monkeypatch.setattr(pwa_transport, 'now', m.now)
    reopen(h, 'admin')
    limits(h, 60, 60)
    pub, shift = publish(h, start, '2026-10-25T06:00:00+01:00', start='2026-10-24', end='2026-10-26')
    worker.dispatch_pending(engine)
    assert not notes(h)
    choose(h, 60, detail=detail)
    _, private, subscription = subscribe(h)
    now += timedelta(seconds=59)
    worker.dispatch_pending(engine)
    assert not notes(h)
    now += timedelta(seconds=1)
    with transaction(engine, write=True) as db:
        checks = duty_reminders.due_checks(db, now, 10)
        assert len(checks) == 1
        for _ in range(2):
            cover_alerts.enqueue(db, checks, kind=KIND)
    worker.dispatch_pending(engine)
    [note] = notes(h)
    assert not notes(h, 'coordinator')
    destination = f'/api/notifications/{note["id"]}/destination'
    current = read(h, 'staff', destination)['notification']
    assert current['reminder_due'] is True
    link = dict(current['link'])
    assert aware(link.pop('duty_start')) == aware(start)
    assert link == {'publication_id': pub, 'shift_id': shift, 'duty_date': start[:10]}
    read(h, 'coordinator', destination, status=404)
    sent = []
    monkeypatch.setattr(pwa_transport, 'post', lambda endpoint, body, headers, timeout:
        (sent.append((json.loads(decrypt(body, private, subscription['keys'])), headers)) or 201, None))
    for _ in range(2):
        worker.dispatch_pending(engine)
        push_delivery.dispatch_pending(engine, h.settings)
    [(payload, headers)] = sent
    assert payload['url'] == '/n/' + note['id']
    assert (payload['title'] == 'Duty reminder') == (detail != 'generic')
    assert (start[:10] in payload['body']) == (detail == 'event_date')
    assert (current['tab_alert_title'], current['tab_alert']) == (payload['title'], payload['body'])
    assert note['message'] not in str(payload)
    # A predecessor worker badges what its tab lists; a current worker also counts this reminder.
    assert payload['unread_current'] == payload['unread']['count'] + 1
    assert 0 < int(headers['TTL']) <= 3600
    assert len(notes(h)) == 1


@RELEASE_C_PENDING
@pytest.mark.usefixtures('active')
def test_predecessor_tabs_never_receive_a_reminder_and_stored_text_names_no_time(ready, monkeypatch):
    h = ready
    engine = h.app.state.engine
    now = aware(START) - timedelta(minutes=30)
    freeze_clock(monkeypatch, lambda: now)
    monkeypatch.setattr(pwa_transport, 'now', m.now)
    reopen(h, 'admin')
    limits(h, 10, 60, detail='generic')
    pub, _ = publish(h)
    choose(h, 30)
    subscribe(h)
    worker.dispatch_pending(engine)
    [note] = notes(h)
    assert not any(clock in note['message'] for clock in ('08:00', '06:00', '07:30', '05:30'))
    assert aware(note['link']['duty_start']) == aware(START)
    destination = f'/api/notifications/{note["id"]}/destination'

    def predecessor_sees_nothing():
        old, new = (read(h, 'staff', '/api/notifications', current=flag) for flag in (False, True))
        assert KIND not in {row['kind'] for row in old['notifications']}
        assert old['unread_total'] == new['unread_total'] - 1
        read(h, 'staff', destination, status=404, current=False)

    predecessor_sees_nothing()
    due = read(h, 'staff', destination)['notification']
    assert due['reminder_due'] is True and due['tab_alert'] == s.NotificationPolicy().generic_message
    h.command('staff', 'notification.preferences.update', {'department_id': h.seed['department_id'],
        'event_overrides': {KIND: {'push': 'off'}}, 'reason': 'No reminder alerts'}, revision=preferences(h)['revision'])
    due = read(h, 'staff', destination)['notification']
    assert due['reminder_due'] is True and 'tab_alert' not in due
    predecessor_sees_nothing()
    cancel_published_duty(h, pub)
    read(h, 'staff', destination, status=404)
    predecessor_sees_nothing()
    [stale] = notes(h)
    assert stale['link'] == {} and stale['message'] == note['message']


@RELEASE_C_PENDING
@pytest.mark.usefixtures('active')
def test_only_assigned_staff_in_the_issuing_department_get_a_reminder(h, monkeypatch):
    now = aware(START) - timedelta(minutes=10)
    freeze_clock(monkeypatch, lambda: now)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        other = second_organisation(db, db.get(m.Identity, h.seed['identities']['staff']).password_hash)
    h.seed['identities'].update(other['identities'])
    identity(h, 'other-staff', ['staff'], h.seed['people'][1])
    choose(h, 10, role='other-staff')
    choose(h, 10, role='b_staff', department_id=other['department_id'])
    publish(h)
    worker.dispatch_pending(engine)
    assert not notes(h) and not notes(h, 'other-staff') and not notes(h, 'b_staff')
    choose(h, 10)
    worker.dispatch_pending(engine)
    [note] = notes(h)
    read(h, 'b_staff', f'/api/notifications/{note["id"]}/destination', status=404)
    assert not notes(h, 'b_staff') and not notes(h, 'other-staff')
    with transaction(engine, write=True) as db:
        db.get(m.Identity, h.seed['identities']['staff']).person_id = h.seed['people'][1]
    assert not notes(h)
    read(h, 'staff', f'/api/notifications/{note["id"]}/destination', status=404)


@RELEASE_C_PENDING
@pytest.mark.usefixtures('active')
@pytest.mark.parametrize('change', ['cancel', 'loss', 'move', 'off', 'policy', 'started', 'disabled'])
def test_recheck_after_claim_before_any_network_send(ready, monkeypatch, change):
    h = ready
    now = aware(START) - timedelta(minutes=30)
    freeze_clock(monkeypatch, lambda: now)
    monkeypatch.setattr(pwa_transport, 'now', m.now)
    engine = h.app.state.engine
    reopen(h, 'admin')
    pub, _ = publish(h)
    worker.dispatch_pending(engine)
    choose(h, 30)
    subscribe(h)
    worker.dispatch_pending(engine)
    [note] = notes(h)
    [claim] = claims(h)
    assert not claims(h)
    # Claiming a timed-duty push fences it as terminal before any provider I/O.
    # These markers must survive a worker crash before _send starts.
    with transaction(engine) as db:
        child = db.get(m.Outbox, claim['outbox_id'])
        assert child.state == 'failed'
        assert child.first_failed_at is not None
        assert child.dead_lettered_at == child.first_failed_at
        assert child.dead_letter_reason == child.last_error == notification_audiences.TIMED_DUTY_UNCONFIRMED[KIND]
    if change == 'off':
        with transaction(engine) as db:
            child = db.get(m.Outbox, claim['outbox_id'])
            assert child.state == 'failed' and child.last_error == 'DUTY_REMINDER_DELIVERY_UNCONFIRMED'
            revision = child.revision
        reopen(h, 'operator')
        h.command('operator', 'outbox.retry', {'reason': 'Guard against duplicate alerts'},
                  claim['outbox_id'], revision, status=409)
        choose(h, None)
    elif change == 'policy':
        limits(h, 1, 15)
    elif change == 'started':
        now = aware(START)
    elif change == 'disabled':
        with transaction(engine, write=True) as db:
            db.get(m.Identity, h.seed['identities']['staff']).disabled = True
    else:
        draft = h.workspace(base=pub)
        [clone] = h.detail(draft)['shifts']
        if change == 'cancel':
            draft = h.command('coordinator', 'shift.action', {'workspace_id': draft['id'],
                'shift_ids': [clone['id']], 'action': 'cancel', 'reason': 'Cancel the duty'},
                revision=draft['revision'])['workspace']
        else:
            start = '2026-10-06T09:00:00+02:00' if change == 'move' else START
            person = h.seed['people'][int(change == 'loss')]
            draft = update_duty(h, draft, clone, start=start,
                participants=[{'person_id': person, 'start': start, 'end': END}])
        amended = h.publish(draft)['publication_id']
        destination = f'/api/notifications/{note["id"]}/destination'
        if change == 'move':
            current = read(h, 'staff', destination)['notification']
            assert current['link']['shift_id'] == clone['id'] and 'tab_alert' not in current
            assert current['reminder_due'] is False
            assert aware(current['link']['duty_start']) == aware(start)
        else:
            read(h, 'staff', destination, status=404)
            assert notes(h)[0]['link'] == {}
    monkeypatch.setattr(pwa_transport, 'post', lambda *args: pytest.fail('Sent stale reminder'))
    push_delivery._send(engine, h.settings, claim)
    with transaction(engine) as db:
        assert db.get(m.Outbox, claim['outbox_id']).state == 'superseded'
    if change == 'move':
        now += timedelta(hours=1)
        reopen(h, 'staff')
        worker.dispatch_pending(engine)
        assert [row['link']['publication_id'] for row in notes(h)] == [amended, amended]


@RELEASE_C_PENDING
@pytest.mark.usefixtures('active')
def test_overnight_start_on_the_next_local_day_and_stale_pending_opt_out(h, monkeypatch):
    # 01:00 local is 23:00 UTC the day before, so the publication window must use the local date.
    start = '2026-10-07T01:00:00+02:00'
    end = '2026-10-07T05:00:00+02:00'
    now = aware(start) - timedelta(minutes=31)
    freeze_clock(monkeypatch, lambda: now)
    engine = h.app.state.engine
    choose(h, 30)
    draft = h.shift(h.workspace(), start, end)
    worker.dispatch_pending(engine)
    assert not notes(h)
    h.publish(draft['workspace'])
    worker.dispatch_pending(engine)
    assert not notes(h)
    now += timedelta(minutes=1)
    with transaction(engine, write=True) as db:
        [check] = duty_reminders.due_checks(db, now, 1)
        assert aware(check['duty_start']) == aware(start)
        cover_alerts.enqueue(db, [check], kind=KIND)
    choose(h, None)
    worker.dispatch_pending(engine)
    assert not notes(h)
    assert outbox(engine, check['event_key'])[0] == 'superseded'


@RELEASE_C_PENDING
@pytest.mark.usefixtures('active')
def test_later_personal_start_inside_a_retained_overnight_duty(h, monkeypatch):
    """Complete bookings are required for new edits. A retained booking from before that rule starts later than its
    duty; the reminder follows this person's start, not the duty's, and nothing changes a published row."""
    shift_start, personal, end = '2026-10-06T22:00:00+02:00', '2026-10-07T01:00:00+02:00', '2026-10-07T05:00:00+02:00'
    dept = h.seed['department_id']
    now = aware(shift_start) - timedelta(minutes=30)
    freeze_clock(monkeypatch, lambda: now)
    engine = h.app.state.engine
    choose(h, 30)
    created = h.shift(h.workspace(), shift_start, end)
    with transaction(engine, write=True) as db:
        workspace = db.get(m.Workspace, created['workspace']['id'])
        [assignment] = db.scalars(select(m.Assignment).where(m.Assignment.shift_id == created['shift_id']))
        assignment.start = aware(personal)
        db.flush()  # Still a draft: the retained booking is written before the rota is issued.
        workspace.status = 'published'
        db.flush()
        sequence = db.scalar(select(func.coalesce(func.max(m.Publication.sequence), 0))
                             .where(m.Publication.department_id == dept)) + 1
        db.add(m.Publication(department_id=dept, workspace_id=workspace.id, sequence=sequence,
            starts_on=workspace.starts_on, ends_on=workspace.ends_on, published_by=h.seed['identities']['coordinator'],
            snapshot={}, validation={'contracts': {'block_quota': 'block-quota-v6', 'programmes': 'programmes-v1'}},
            fingerprint='retained-partial-booking'))
    worker.dispatch_pending(engine)
    assert not notes(h)
    now = aware(personal) - timedelta(minutes=31)
    reopen(h, 'staff')
    worker.dispatch_pending(engine)
    assert not notes(h)
    now += timedelta(minutes=1)
    worker.dispatch_pending(engine)
    [note] = notes(h)
    assert aware(note['link']['duty_start']) == aware(personal) and note['link']['shift_id'] == created['shift_id']


@RELEASE_C_PENDING
@pytest.mark.usefixtures('active')
def test_suppressed_reminder_returns_after_a_lead_change_and_delivered_work_never_repeats(h, monkeypatch):
    now = aware(START) - timedelta(minutes=60)
    freeze_clock(monkeypatch, lambda: now)
    engine = h.app.state.engine
    publish(h)
    choose(h, 60)
    with transaction(engine, write=True) as db:
        [check] = duty_reminders.due_checks(db, now, 10)
        cover_alerts.enqueue(db, [check], kind=KIND)
    choose(h, 30)
    worker.dispatch_pending(engine)
    assert not notes(h)
    state, suppressed, _ = outbox(engine, check['event_key'])
    assert state == 'superseded'

    now = aware(START) - timedelta(minutes=30)
    # Two workers discover the returning reminder before either enqueues it.
    found = []
    for _ in range(2):
        with transaction(engine) as db:
            found.append(duty_reminders.due_checks(db, now, 10))
    assert [[row['event_key'] for row in rows] for rows in found] == [[check['event_key']]] * 2
    assert found[0][0]['lead_minutes'] == 30
    for rows in found:
        with transaction(engine, write=True) as db:
            cover_alerts.enqueue(db, rows, kind=KIND)
    assert outbox(engine, check['event_key'])[:2] == ('queued', suppressed + 1)
    for _ in range(2):
        worker.dispatch_pending(engine)
    reopen(h, 'staff')
    [note] = notes(h)

    # Delivered work is never rediscovered, and neither a later enqueue nor a suppressed state reopens it.
    with transaction(engine, write=True) as db:
        assert duty_reminders.due_checks(db, now, 10) == []
        row = db.scalar(select(m.Outbox).where(m.Outbox.event_key == check['event_key']))
        row.state = 'superseded'
        row.revision += 1
    with transaction(engine, write=True) as db:
        cover_alerts.enqueue(db, found[0], kind=KIND)
    worker.dispatch_pending(engine)
    assert outbox(engine, check['event_key'])[0] == 'superseded'
    assert [row['id'] for row in notes(h)] == [note['id']]


@RELEASE_C_PENDING
@pytest.mark.usefixtures('active')
@pytest.mark.parametrize('interruption', ['opt_out', 'failure'])
def test_each_reminder_is_checked_in_its_own_savepoint(h, monkeypatch, interruption):
    dept = h.seed['department_id']
    now = aware(START) - timedelta(minutes=30)
    freeze_clock(monkeypatch, lambda: now)
    engine = h.app.state.engine
    identity(h, 'second-staff', ['staff'], h.seed['people'][1])
    publish(h, people=h.seed['people'][:2])
    choose(h, 30)
    choose(h, 30, role='second-staff')
    with transaction(engine, write=True) as db:
        checks = duty_reminders.due_checks(db, now, 10)
        cover_alerts.enqueue(db, checks, kind=KIND)
    recipients = {check['recipient_id'] for check in checks}
    assert recipients == {h.seed['identities']['staff'], h.seed['identities']['second-staff']}
    changed = []
    if interruption == 'opt_out':
        deliver = worker.deliver_notifications

        def deliver_then_withdraw(db, event, **values):
            deliver(db, event, **values)
            if event.kind == KIND and not changed:
                # The other recipient opts out after the batch claimed both reminders.
                other = next(iid for iid in recipients if iid != event.payload['recipient_id'])
                latest = pwa.latest(db, m.NotificationPreferenceVersion, dept, other)
                db.add(m.NotificationPreferenceVersion(department_id=dept, identity_id=other, previous_id=latest.id,
                    revision=latest.revision + 1, actor_id=other, reason='Opted out mid-batch', effective_from=m.now(),
                    definition={**latest.definition, 'duty_reminder_minutes': None}))
                db.flush()
                changed.append(other)
        monkeypatch.setattr(worker, 'deliver_notifications', deliver_then_withdraw)
    else:
        resolve = duty_reminders.resolve

        def failing_once(db, department_id, pending, **values):
            if not changed:
                changed.append(next(iter(pending.values()))['recipient_id'])
                raise RuntimeError('Synthetic resolution failure')
            return resolve(db, department_id, pending, **values)
        monkeypatch.setattr(duty_reminders, 'resolve', failing_once)
    worker.dispatch_pending(engine)
    with transaction(engine) as db:
        rows = {check['recipient_id']: db.scalar(select(m.Outbox).where(m.Outbox.event_key == check['event_key']))
                for check in checks}
        delivered = {iid for iid, row in rows.items() if db.scalar(select(func.count()).select_from(
            m.Notification).where(m.Notification.outbox_id == row.id))}
        [stopped] = changed
        assert delivered == recipients - {stopped}
        assert rows[stopped].state == ('superseded' if interruption == 'opt_out' else 'retry')
        assert rows[stopped].last_error == (None if interruption == 'opt_out' else 'RuntimeError')


@RELEASE_C_PENDING
@pytest.mark.usefixtures('active')
@pytest.mark.parametrize('outcome', ['sent', 'opted_out'])
def test_email_is_independent_of_push_and_opt_out_survives_switching_email_off(h, monkeypatch, outcome):
    dept = h.seed['department_id']
    now = aware(START) - timedelta(minutes=30)
    freeze_clock(monkeypatch, lambda: now)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        db.get(m.Department, dept).email_settings = s.EmailSettings(smtp_enabled=True,
            sender_address='rota@example.org', smtp_host='relay.example.org').model_dump(mode='json')
        db.get(m.Person, h.seed['people'][0]).work_email = 'staff@example.org'
    # Department alerts stay off: email alone carries this reminder.
    h.command('staff', 'notification.preferences.update', {'department_id': dept, 'duty_reminder_minutes': 30,
        'event_overrides': {KIND: {'push': 'off', 'email': 'on'}}, 'reason': 'Email me'},
        revision=preferences(h)['revision'])
    assert not h.get('staff', '/api/me/push')['enabled']
    publish(h)
    worker.dispatch_pending(engine)
    [note] = notes(h)
    sent = []
    monkeypatch.setattr(email_delivery, 'send', lambda *args: sent.append('email'))
    if outcome == 'opted_out':
        choose(h, None)
    email_delivery.dispatch_one(engine, h.settings, dept)
    assert not email_delivery.dispatch_one(engine, h.settings, dept)
    with transaction(engine) as db:
        child = db.scalar(select(m.Outbox).join(m.EmailDelivery, m.EmailDelivery.outbox_id == m.Outbox.id)
                          .where(m.EmailDelivery.source_outbox_id == note['outbox_id']))
        assert (child.state, child.last_error) == (('sent', None) if outcome == 'sent'
                                                   else ('available_in_app', 'EMAIL_ACCESS_ENDED'))
    assert sent == (['email'] if outcome == 'sent' else [])

    with transaction(engine, write=True) as db:
        db.get(m.Department, dept).email_settings = {}
    choose(h, 45)
    assert preferences(h)['event_channels'][KIND] == {'push': 'off', 'email': 'on', 'urgency': 'normal'}
    h.command('staff', 'notification.preferences.update', {'department_id': dept,
        'event_overrides': {**preferences(h)['event_channels'], 'publication': {'email': 'on'}},
        'reason': 'New email choice'}, revision=preferences(h)['revision'], status=409)
    h.command('staff', 'notification.preferences.update', {'department_id': dept,
        'event_overrides': {KIND: {'push': 'off', 'email': 'off'}}, 'reason': 'Email off'},
        revision=preferences(h)['revision'])
    choose(h, None)
    assert preferences(h)['duty_reminder_minutes'] is None


@RELEASE_C_PENDING
@pytest.mark.usefixtures('active')
def test_retry_reply_receipt_and_stored_key_name_no_person_duty_or_time(h, monkeypatch):
    dept = h.seed['department_id']
    now = aware(START) - timedelta(minutes=30)
    freeze_clock(monkeypatch, lambda: now)
    engine = h.app.state.engine
    pub, shift = publish(h)
    choose(h, 30)
    with transaction(engine, write=True) as db:
        [check] = duty_reminders.due_checks(db, now, 1)
        cover_alerts.enqueue(db, [check], kind=KIND)
        row = db.scalar(select(m.Outbox).where(m.Outbox.event_key == check['event_key']))
        row.state, row.last_error, row.attempts = 'failed', 'OperationalError', 5
        row.revision += 1
        event_id, revision = row.id, row.revision
    identifying = {h.seed['identities']['staff'], h.seed['people'][0], shift, pub,
                   aware(START).isoformat(), '2026-10-06T06:00:00', '2026-10-06T08:00:00'}
    assert not any(value in check['event_key'] for value in identifying | {dept})
    reopen(h, 'operator')
    key = str(uuid.uuid4())
    reply = h.command('operator', 'outbox.retry', {'reason': 'Retry a failed reminder'}, event_id, revision, key=key)
    for stored in (reply, h.committed('operator', key)):
        assert 'payload' not in stored['event'] and stored['event']['event_key'] != check['event_key']
        assert stored['event']['event_key'].startswith(KIND + ':')
        assert not any(value in json.dumps(stored) for value in identifying)


@RELEASE_C_PENDING
@pytest.mark.usefixtures('active')
def test_reminder_reads_stay_flat_as_the_department_grows_and_simultaneous_starts_are_bounded(h, monkeypatch):
    now = aware(START) - timedelta(minutes=30)
    freeze_clock(monkeypatch, lambda: now)
    engine = h.app.state.engine

    def discovery(limit=10):
        with transaction(engine) as db, statements(engine) as seen:
            found = duty_reminders.due_checks(db, now, limit)
        return found, len(seen)

    choose(h, 30)
    quiet, quiet_reads = discovery()
    identity(h, 'second-staff', ['staff'], h.seed['people'][1])
    identity(h, 'third-staff', ['staff'], h.seed['people'][2])
    for role in ('second-staff', 'third-staff'):
        choose(h, 30, role=role)
    assert quiet == [] and discovery()[1] == quiet_reads  # No duty: reads do not grow with opted-in staff.

    publish(h, people=h.seed['people'][:3])
    found, reads = discovery(limit=2)
    assert len(found) == 2
    with transaction(engine, write=True) as db:
        cover_alerts.enqueue(db, found, kind=KIND)
    [last], _ = discovery(limit=2)
    assert last['event_key'] not in {row['event_key'] for row in found}
    with transaction(engine, write=True) as db:
        cover_alerts.enqueue(db, [last], kind=KIND)
    worker.dispatch_pending(engine)
    for role in ('staff', 'second-staff', 'third-staff'):
        assert len(notes(h, role)) == 1

    def recheck():
        with transaction(engine) as db, statements(engine) as seen:
            note = db.scalar(select(m.Notification).join(m.Outbox).where(
                m.Outbox.kind == KIND, m.Notification.identity_id == h.seed['identities']['staff']))
            assert pwa.notification_reaches(db, note)
        return len(seen)

    before = recheck()
    for index in range(3):
        identity(h, f'coordinator-{index}', ['coordinator'])
    assert recheck() == before  # A delivery recheck reads this recipient's roles, not the department's.


def switch(h, monkeypatch, active):
    """Deploy the writer or roll back to this reader: the code constant flips and the process restarts, so sessions
    are new and no in-process discovery position survives."""
    monkeypatch.setattr(notification_audiences, 'DUTY_REMINDERS_ACTIVE', active)
    duty_reminders._positions.clear()
    reopen(h, *list(h.clients))


def stored(engine, cls):
    with transaction(engine) as db:
        return {row.id: (row.revision, row.definition) for row in db.scalars(select(cls))}


def agreed(h, engine):
    """Effective preferences, discovery's opt-ins and delivery's leads all read the same latest choice."""
    dept, staff = h.seed['department_id'], h.seed['identities']['staff']
    with transaction(engine) as db:
        opted = duty_reminders._opted_in(db).get(dept, {}).get(staff)
        lead = duty_reminders._leads(db, dept, [staff]).get(staff)
    shown = preferences(h).get('duty_reminder_minutes')
    assert opted == lead == shown
    return shown


@RELEASE_C_PENDING
def test_rollback_round_trip_keeps_retained_settings_and_never_revives_consent(h, monkeypatch):
    dept, staff = h.seed['department_id'], h.seed['identities']['staff']
    engine = h.app.state.engine
    now = aware(START) - timedelta(minutes=30)
    freeze_clock(monkeypatch, lambda: now)
    with transaction(engine) as db:
        # Fixture assumptions: staff is the first seeded person and has no saved notification choices yet.
        assert db.get(m.Identity, staff).person_id == h.seed['people'][0]
        assert pwa.latest(db, m.NotificationPreferenceVersion, dept, staff) is None
    publish(h)
    P, V = m.NotificationPolicyVersion, m.NotificationPreferenceVersion
    channels = {event['id']: {'push': 'on'} for event in s.PWA_NOTIFICATION_EVENTS if event['id'] != KIND}

    # Reader: an ordinary save is exactly what the predecessor would store.
    switch(h, monkeypatch, False)
    saved = {'event_overrides': {'publication': {'push': 'off'}}, 'detail': 'generic'}
    first = h.command('staff', 'notification.preferences.update', {'department_id': dept, **saved,
        'reason': 'Reader save'}, revision=preferences(h)['revision'])
    with transaction(engine) as db:
        row = db.get(V, first['version_id'])
        expected_row = s.NotificationPreferences.model_validate(saved).model_dump(mode='json')
        expected_row.pop('duty_reminder_minutes')
        assert row.definition == expected_row

    # Writer: a range, a choice, reminder channels and department defaults, all with kept receipts.
    switch(h, monkeypatch, True)
    receipts = []

    def kept(role, kind, payload, revision):
        key = str(uuid.uuid4())
        reply = h.command(role, kind, payload, revision=revision, key=key)
        receipts.append((role, kind, payload, revision, key))
        return reply

    policy_revision = preferences(h)['policy_revision']
    kept('admin', 'notification.policy.update', {'department_id': dept, 'push_enabled': True,
        'lock_screen_detail': 'generic', 'duty_reminder_range': {'minimum': 10, 'maximum': 60},
        'event_defaults': {**channels, KIND: {'push': 'off'}}, 'reason': 'Writer policy'}, policy_revision)
    # A tab that does not show the reminder omits it from the map; omission keeps the department default.
    h.command('admin', 'notification.policy.update', {'department_id': dept, 'push_enabled': True,
        'lock_screen_detail': 'generic', 'event_defaults': channels, 'reason': 'Omitting tab'},
        revision=preferences(h)['policy_revision'])
    with transaction(engine) as db:
        assert pwa.latest(db, P, dept).definition['event_defaults'][KIND]['push'] == 'off'
        assert pwa.latest(db, P, dept).definition['duty_reminder_range'] == {'minimum': 10, 'maximum': 60}
    kept('staff', 'notification.preferences.update', {'department_id': dept, 'duty_reminder_minutes': 30,
        'reason': 'Writer opt-in'}, preferences(h)['revision'])
    kept('staff', 'notification.preferences.update', {'department_id': dept, 'event_overrides': {
        **preferences(h)['event_channels'], KIND: {'push': 'off'}}, 'reason': 'Writer channels'},
        preferences(h)['revision'])
    h.command('staff', 'notification.preferences.update', {'department_id': dept, 'event_overrides': {
        'publication': {'push': 'on'}}, 'reason': 'Omitting tab'}, revision=preferences(h)['revision'])
    assert preferences(h)['event_channels'][KIND]['push'] == 'off'
    kept('staff', 'notification.preferences.undo', {'department_id': dept, 'version_id': first['version_id'],
        'reason': 'Writer Undo'}, preferences(h)['revision'])
    assert preferences(h)['event_channels'][KIND]['push'] == 'off' and agreed(h, engine) == 30
    writer_rows = {cls: stored(engine, cls) for cls in (P, V)}

    # Reader again: nothing hidden is shown or replayed, and ordinary saves and Undo keep what the writer kept.
    switch(h, monkeypatch, False)
    assert not REMINDER_FIELDS & set(preferences(h)) and KIND not in preferences(h)['event_channels']
    assert 'duty_reminder_range' not in h.get('admin', '/api/admin/notifications/policy')['policy']
    for path, field, events in (('/api/me/notification-preferences/history', 'duty_reminder_minutes', 'event_overrides'),
                                ('/api/admin/notifications/policy/history', 'duty_reminder_range', 'event_defaults')):
        role = 'admin' if 'admin' in path else 'staff'
        for version in h.get(role, path)['versions']:
            assert field not in version['definition'] and KIND not in version['definition'].get(events, {})
    for role, kind, payload, revision, key in receipts:
        for reply in (h.command(role, kind, payload, revision=revision, key=key), h.committed(role, key)):
            text = json.dumps(reply)
            assert KIND not in text and not REMINDER_FIELDS & set(reply.get('preferences') or {})
            assert 'duty_reminder_range' not in (reply.get('policy') or {})
    for role, kind, payload in (
            ('staff', 'notification.preferences.update', {'detail': 'generic', 'reason': 'Unrelated'}),
            ('staff', 'notification.preferences.update', {'event_overrides': {'publication': {'push': 'off'}},
                                                          'reason': 'Unrelated map'}),
            ('staff', 'notification.preferences.undo', {'version_id': first['version_id'], 'reason': 'Generic Undo'}),
            ('admin', 'notification.policy.update', {'push_enabled': True, 'lock_screen_detail': 'event',
                                                     'event_defaults': channels, 'reason': 'Unrelated'}),
            ('admin', 'notification.policy.undo', {'version_id': next(iter(writer_rows[P])), 'reason': 'Undo'})):
        revision = preferences(h)['policy_revision' if role == 'admin' else 'revision']
        reply = h.command(role, kind, {'department_id': dept, **payload}, revision=revision)
        assert KIND not in json.dumps(reply) and 'duty_reminder_range' not in (reply.get('policy') or {})
    for cls, shape in ((P, reminder_store.POLICY), (V, reminder_store.PREFERENCE)):
        now_rows = stored(engine, cls)
        assert {key: now_rows[key] for key in writer_rows[cls]} == writer_rows[cls]  # history untouched
        kept = max(writer_rows[cls].values(), key=lambda row: row[0])[1]
        latest = max(now_rows.values(), key=lambda row: row[0])[1]
        assert reminder_store.hidden(shape, latest) == reminder_store.hidden(shape, kept)
    with transaction(engine) as db:
        assert duty_reminders.due_checks(db, now, 10) == []
    worker.dispatch_pending(engine)
    assert not notes(h)

    # Writer again after a restart: the kept choice, range and channels agree everywhere and send once.
    switch(h, monkeypatch, True)
    assert agreed(h, engine) == 30 and preferences(h)['duty_reminder_range'] == {'minimum': 10, 'maximum': 60}
    assert preferences(h)['event_channels'][KIND]['push'] == 'off'
    for _ in range(2):
        worker.dispatch_pending(engine)
    assert len(notes(h)) == 1

    # Explicit off wins: a generic Undo to the opted-in version never opts back in.
    opted_version = next(version_id for version_id, (_, definition) in writer_rows[V].items()
                         if definition.get('duty_reminder_minutes') == 30)
    choose(h, None)
    h.command('staff', 'notification.preferences.undo', {'department_id': dept, 'version_id': opted_version,
        'reason': 'Generic Undo'}, revision=preferences(h)['revision'])
    assert agreed(h, engine) is None and preferences(h)['paused_duty_reminder_minutes'] is None

    # The reader writes no reminder setting, not even an off: the retained choice stays exactly as kept, and only B
    # (explicit off) or C may change it.
    choose(h, 45)
    switch(h, monkeypatch, False)
    before = stored(engine, V)
    refused = h.command('staff', 'notification.preferences.update', {'department_id': dept,
        'duty_reminder_minutes': None, 'reason': 'Turn off reminder'}, revision=preferences(h)['revision'], status=409)
    assert refused['error']['code'] == 'DUTY_REMINDERS_INACTIVE'
    assert stored(engine, V) == before
    switch(h, monkeypatch, True)
    assert agreed(h, engine) == 45


@pytest.mark.usefixtures('active')
def test_stale_concurrent_saves_and_opt_out_never_overwrite_each_other(h, monkeypatch):
    dept = h.seed['department_id']
    freeze_clock(monkeypatch, lambda: aware(START) - timedelta(minutes=30))
    choose(h, 30)
    revision = preferences(h)['revision']
    h.command('staff', 'notification.preferences.update', {'department_id': dept, 'duty_reminder_minutes': None,
        'reason': 'Opt out'}, revision=revision)
    stale = h.command('staff', 'notification.preferences.update', {'department_id': dept, 'detail': 'generic',
        'reason': 'Stale tab'}, revision=revision, status=409)
    assert stale['error']['code'] == 'STALE_REVISION'
    assert preferences(h)['duty_reminder_minutes'] is None


@RELEASE_C_PENDING
@pytest.mark.usefixtures('active')
def test_unrelated_preferences_and_email_settings_never_change_reminder_consent(h, monkeypatch):
    dept = h.seed['department_id']
    freeze_clock(monkeypatch, lambda: aware(START) - timedelta(minutes=30))
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        assert not pwa.email_configured(db, dept)  # Fixture assumption: the seed department has no email.
        db.get(m.Department, dept).email_settings = s.EmailSettings(smtp_enabled=True,
            sender_address='rota@example.org', smtp_host='relay.example.org').model_dump(mode='json')
    choose(h, 30)
    h.command('staff', 'notification.preferences.update', {'department_id': dept, 'event_overrides': {
        **preferences(h)['event_channels'], KIND: {'push': 'off', 'email': 'on'}}, 'reason': 'Email me'},
        revision=preferences(h)['revision'])
    for change in ({'detail': 'generic'}, {'event_overrides': {'publication': {'push': 'off'}}},
                   {'event_overrides': {**preferences(h)['event_channels'], 'publication': {'push': 'on'}}}):
        h.command('staff', 'notification.preferences.update', {'department_id': dept, **change,
            'reason': 'Unrelated'}, revision=preferences(h)['revision'])
        assert agreed(h, engine) == 30
        assert preferences(h)['event_channels'][KIND] == {'push': 'off', 'email': 'on', 'urgency': 'normal'}
    with transaction(engine, write=True) as db:
        db.get(m.Department, dept).email_settings = {}
    versions = stored(engine, m.NotificationPreferenceVersion)
    assert agreed(h, engine) == 30 and stored(engine, m.NotificationPreferenceVersion) == versions
    # A kept email choice and an unrelated change still save once email is off; a new email choice does not.
    h.command('staff', 'notification.preferences.update', {'department_id': dept, 'detail': None,
        'reason': 'Unrelated after email off'}, revision=preferences(h)['revision'])
    h.command('staff', 'notification.preferences.update', {'department_id': dept, 'event_overrides': {
        **preferences(h)['event_channels'], 'publication': {'email': 'on'}}, 'reason': 'New email'},
        revision=preferences(h)['revision'], status=409)
    assert agreed(h, engine) == 30
    choose(h, None)
    assert agreed(h, engine) is None


@RELEASE_C_PENDING
@pytest.mark.usefixtures('active')
def test_older_tab_counts_badge_stream_list_and_mark_all_read_agree(h, monkeypatch):
    dept = h.seed['department_id']
    now = aware(START) - timedelta(minutes=30)
    freeze_clock(monkeypatch, lambda: now)
    engine = h.app.state.engine
    publish(h)
    choose(h, 30)
    worker.dispatch_pending(engine)
    [note] = notes(h)

    def counts(current):
        headers = CURRENT_TAB if current else {}
        client = h.client('staff')
        stream = client.get('/api/events', params={'once': 'true', **(CURRENT_TAB if current else {})})
        assert stream.status_code == 200, stream.text
        [streamed] = [json.loads(line[5:]) for line in stream.text.splitlines()
                      if line.startswith('data:') and '"unread"' in line][:1]
        return {'list': client.get('/api/notifications', headers=headers).json()['unread_total'],
                'pulse': client.get('/api/pulse', headers=headers).json()['unread'],
                'badge': client.get('/api/me/push', headers=headers).json()['unread']['count'],
                'stream': streamed['unread']}

    old, new = counts(False), counts(True)
    assert len(set(old.values())) == 1 and len(set(new.values())) == 1
    assert new['list'] == old['list'] + 1
    with transaction(engine) as db:
        actor = SimpleNamespace(identity_id=h.seed['identities']['staff'], department_id=dept,
                                person_id=h.seed['people'][0], roles=frozenset({'staff'}))
        assert notifications.unread_snapshot(db, actor, kinds=frozenset())['count'] == old['list']
        assert notifications.unread_snapshot(db, actor, kinds=frozenset({KIND}))['count'] == new['list']

    # Mark all as read from an older tab reads what it lists, never the reminder it was not shown.
    response = h.client('staff').post('/api/commands', headers={'idempotency-key': str(uuid.uuid4())},
        json={'kind': 'notification.ack_all', 'payload': {'reason': 'Mark all read'}})
    assert response.status_code == 200, response.text
    assert response.json()['unread_total'] == 0 == counts(False)['list']
    assert counts(True) == dict.fromkeys(('list', 'pulse', 'badge', 'stream'), 1)
    assert notes(h)[0]['id'] == note['id'] and notes(h)[0]['read_at'] is None


@RELEASE_C_PENDING
@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.usefixtures('active')
@pytest.mark.parametrize('race', ['competing_workers', 'consent_lost', 'eligibility_lost'])
def test_postgres_one_reminder_survives_real_concurrency_and_rechecks_committed_changes(h, monkeypatch, race):
    """Independent PostgreSQL transactions on separate threads, synchronised at the point that matters: after each
    worker's discovery transaction has read the due reminder and before any worker writes. Sequential calls cannot
    show this interleaving."""
    engine = h.app.state.engine
    assert engine.dialect.name == 'postgresql'
    now = aware(START) - timedelta(minutes=30)
    freeze_clock(monkeypatch, lambda: now)
    pub, _ = publish(h)
    choose(h, 30)
    discover = duty_reminders.due_checks
    workers = 2 if race == 'competing_workers' else 1
    discovered, changed = Barrier(workers + (race != 'competing_workers')), Event()

    def discover_then_hold(db, at, limit):
        found = discover(db, at, limit)
        assert len(found) == 1
        discovered.wait(timeout=30)  # Every worker holds its open read transaction with the reminder in hand.
        assert race == 'competing_workers' or changed.wait(timeout=30)
        return found
    monkeypatch.setattr(duty_reminders, 'due_checks', discover_then_hold)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        running = [pool.submit(worker.dispatch_pending, engine) for _ in range(workers)]
        if race != 'competing_workers':
            discovered.wait(timeout=30)
            # Committed in its own transaction while the worker's discovery transaction is still open.
            choose(h, None) if race == 'consent_lost' else cancel_published_duty(h, pub)
            changed.set()
        for future in running:
            future.result(timeout=60)
    monkeypatch.setattr(duty_reminders, 'due_checks', discover)
    worker.dispatch_pending(engine)
    with transaction(engine) as db:
        rows = list(db.scalars(select(m.Outbox).where(m.Outbox.kind == KIND)))
        delivered = db.scalar(select(func.count()).select_from(m.Notification).join(m.Outbox).where(m.Outbox.kind == KIND))
    assert len(rows) == 1
    if race == 'competing_workers':
        assert delivered == 1 and len(notes(h)) == 1
    else:
        assert delivered == 0 and rows[0].state == 'superseded' and not notes(h)
