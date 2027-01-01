"""Regression coverage for issue #4854: archived published rotas in rest hints and queued notices.

Verifies both parts end-to-end:
1. Archiving an upcoming published rota removes its short-rest hints from the calendar and both swap
   surfaces (/api/swaps + /api/requests/all, and /api/swaps/options); restoring brings them back.
   `own_published_duties` also short-circuits without querying shifts/assignments when no counted
   publications overlap the window.
2. Archiving a published rota before the worker runs suppresses the queued publish notice across
   every role (staff, approver, coordinator) and every channel (in-app, push, email); restoring it
   after its period has ended does not retroactively spam staff with a stale publish notice.
"""
from datetime import date, timedelta

from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import person_workload, pwa
from apps.worker import email_delivery, push_delivery
from packages.contracts import schemas as s
from packages.domain.time import aware
from .clock_support import freeze_clock
from .governance_support import identity
from .test_archived_rota_counts import archive, day
from .test_archived_rota_withdrawn import deliver, inbox, publication_of
from .test_open_swaps import audience_ready
from .test_pwa_push import ready, subscribe  # noqa: F401


def _add_min_rest_rule(h, hours=11):
    policy = h.command('coordinator', 'policy.create', {
        'name': f'Minimum rest {hours}h',
        'owner': 'Rota coordinator',
        'source': 'Department rest standard',
        'starts_on': '2026-10-01',
        'definition': {'rule': {'kind': 'min_rest', 'hours': hours}},
    })['record']
    h.command('approver', 'policy.activate', {'reason': 'Activate rest rule'}, policy['id'], policy['revision'])
    return policy


def _publish_rota(h, name, start, end, specs):
    workspace = h.workspace(name, start=start, end=end)
    for start_iso, end_iso, people in specs:
        workspace = h.shift(workspace, start_iso, end_iso, people=people)['workspace']
    published = h.publish(workspace)
    snapshot = h.get('coordinator', '/api/publications/' + published['publication_id'])['snapshot']
    by_key = {
        (participant['person_id'], shift['start']): participant['id']
        for shift in snapshot['shifts']
        for participant in shift['participants']
    }
    return published['workspace'], published['publication_id'], by_key


def test_archiving_an_upcoming_rota_clears_short_rest_hints_on_calendar_and_both_swap_pages_and_restore_brings_them_back(h):
    _add_min_rest_rule(h, hours=11)
    staff_one, staff_two = h.seed['people'][0], h.seed['people'][1]
    identity(h, 'staff_two', ['staff'], staff_two)

    # Two upcoming rotas (today is 2026-10-03) with an 11.5h short rest across their boundary:
    # Oct 11 08:00-20:00 (Rota 1) -> Oct 12 07:30-15:30 (Rota 2).
    rota_one, _, _ = _publish_rota(h, 'First upcoming rota', '2026-10-05', '2026-10-12', [
        ('2026-10-11T08:00:00+02:00', '2026-10-11T20:00:00+02:00', [staff_one, staff_two]),
    ])
    _, pub_two_id, seats_two = _publish_rota(h, 'Second upcoming rota', '2026-10-12', '2026-10-19', [
        ('2026-10-12T07:30:00+02:00', '2026-10-12T15:30:00+02:00', [staff_one]),
        ('2026-10-15T08:00:00+02:00', '2026-10-15T16:00:00+02:00', [staff_two]),
    ])

    offered_id = seats_two[(staff_one, aware('2026-10-12T07:30:00+02:00').isoformat())]
    return_id = seats_two[(staff_two, aware('2026-10-15T08:00:00+02:00').isoformat())]

    exchange_offer = h.command('staff', 'swap.offer', {
        'kind': 'exchange',
        'publication_id': pub_two_id,
        'assignment_id': offered_id,
        'recipient_person_id': staff_two,
        'expires_at': (m.now() + timedelta(days=1)).isoformat(),
        'reason': 'Direct exchange across boundary',
    })['swap']

    def read_hints():
        cal = h.get('staff', '/api/calendar?start=2026-10-12&end=2026-10-14&person_id=' + staff_one)
        [cal_duty] = [e for e in cal['events'] if e['kind'] == 'duty']
        requests_list = {row['id']: row for row in h.get('staff_two', '/api/requests/all?type=swap')['items']}
        swap_detail = h.get('staff_two', '/api/swaps/' + exchange_offer['id'])['swap']
        swap_options = h.get('staff_two', '/api/swaps/options?swap_id=' + exchange_offer['id'])
        option_by_id = {row['assignment_id']: row for row in swap_options['assignments']}
        return {
            'calendar': cal_duty['turnaround'],
            'requests_swap': requests_list[exchange_offer['id']]['viewer_turnaround'],
            'swap_detail': swap_detail['viewer_turnaround'],
            'swap_options': option_by_id[return_id]['viewer_turnaround'],
        }

    before = read_hints()
    for name, turnaround in before.items():
        assert turnaround['rest_before_hours'] == 11.5, name
        assert turnaround['tight_turnaround'] is True, name

    archived = archive(h, rota_one)
    while_archived = read_hints()
    for name, turnaround in while_archived.items():
        assert turnaround['rest_before_hours'] is None, name
        assert turnaround['tight_turnaround'] is False, name

    h.lifecycle(archived, 'restore')
    after_restore = read_hints()
    for name, turnaround in after_restore.items():
        assert turnaround['rest_before_hours'] == 11.5, name
        assert turnaround['tight_turnaround'] is True, name


def test_archiving_an_upcoming_rota_also_clears_open_give_swap_options_hint_and_restore_brings_it_back(h):
    _add_min_rest_rule(h, hours=11)
    staff_one, staff_two = h.seed['people'][0], h.seed['people'][1]
    identity(h, 'staff_two', ['staff'], staff_two)

    rota_one, _, _ = _publish_rota(h, 'First upcoming rota', '2026-10-05', '2026-10-12', [
        ('2026-10-11T08:00:00+02:00', '2026-10-11T20:00:00+02:00', [staff_two]),
    ])
    _, pub_two_id, seats_two = _publish_rota(h, 'Second upcoming rota', '2026-10-12', '2026-10-19', [
        ('2026-10-12T07:30:00+02:00', '2026-10-12T15:30:00+02:00', [staff_one]),
    ])

    offered_id = seats_two[(staff_one, aware('2026-10-12T07:30:00+02:00').isoformat())]
    give_offer = h.command('staff', 'swap.offer', {
        'kind': 'give',
        'publication_id': pub_two_id,
        'assignment_id': offered_id,
        'expires_at': (m.now() + timedelta(days=1)).isoformat(),
        'reason': 'Open give-away across boundary',
    })['swap']
    audience_ready(h)

    def read_give():
        return (
            h.get('staff_two', '/api/swaps/' + give_offer['id'])['swap']['viewer_turnaround'],
            h.get('staff_two', '/api/swaps/options?swap_id=' + give_offer['id'])['viewer_turnaround'],
        )

    for turnaround in read_give():
        assert turnaround['rest_before_hours'] == 11.5 and turnaround['tight_turnaround'] is True

    archived = archive(h, rota_one)
    for turnaround in read_give():
        assert turnaround['rest_before_hours'] is None and turnaround['tight_turnaround'] is False

    h.lifecycle(archived, 'restore')
    for turnaround in read_give():
        assert turnaround['rest_before_hours'] == 11.5 and turnaround['tight_turnaround'] is True


def test_own_published_duties_short_circuits_when_all_publications_are_archived(h):
    staff_one = h.seed['people'][0]
    rota_one, _, _ = _publish_rota(h, 'Archived future rota', '2026-10-10', '2026-10-17', [
        ('2026-10-11T08:00:00+02:00', '2026-10-11T16:00:00+02:00', [staff_one]),
    ])
    archive(h, rota_one)

    statements = []

    def record_sql(_conn, _cursor, statement, *_args):
        statements.append(statement)

    event.listen(h.app.state.engine, 'before_cursor_execute', record_sql)
    try:
        with transaction(h.app.state.engine) as db:
            duties = person_workload.own_published_duties(
                db, h.seed['department_id'], staff_one, date(2026, 10, 10), date(2026, 10, 18), 'Europe/Berlin',
            )
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', record_sql)

    assert duties == []
    assert not any('FROM assignments' in sql or 'JOIN shifts' in sql for sql in statements)


def test_archiving_before_worker_runs_sends_no_notice_on_any_channel_and_ended_restore_stays_quiet(ready, monkeypatch):  # noqa: F811
    h = ready
    staff_one = h.get('staff', '/api/me')['person_id']
    staff_two = next(person_id for person_id in h.seed['people'] if person_id != staff_one)
    identity(h, 'staff_b', ['staff'], person=staff_two)

    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).email_settings = s.EmailSettings(
            smtp_enabled=True,
            sender_address='rota@example.org',
            smtp_host='relay.example.org',
        ).model_dump(mode='json')
        db.get(m.Person, staff_one).work_email = 'staff-one@example.org'
        db.get(m.Person, staff_two).work_email = 'staff-two@example.org'
        approver_id = h.seed['identities']['approver']
        if db.scalar(select(m.Account.id).where(m.Account.identity_id == approver_id)) is None:
            db.add(m.Account(identity_id=approver_id, username='approver-synthetic', email='approver@example.org'))

    h.command('admin', 'notification.policy.update', {
        'department_id': h.seed['department_id'],
        'push_enabled': True,
        'event_defaults': {kind: {'email': 'on'} for kind in ('publication', 'duty_changed')},
        'reason': 'Enable push and email',
    }, revision=2)
    subscribe(h, 'staff')
    subscribe(h, 'approver', endpoint='https://fcm.googleapis.com/opaque-capability-approver', hint='test-device-approver')

    sent_channels = []
    monkeypatch.setattr(push_delivery.transport, 'post', lambda *_args: (sent_channels.append('push') or 201, None))
    monkeypatch.setattr(email_delivery, 'send', lambda *_args: sent_channels.append('email'))

    workspace = h.workspace('Archived before worker', '2026-10-05', '2026-10-12')
    workspace = h.shift(workspace, *day(6, '08:00', '12:00'), people=[staff_one])['workspace']
    workspace = h.shift(workspace, *day(7, '08:00', '12:00'), people=[staff_two])['workspace']
    published = h.publish(workspace)['workspace']
    pub_id = publication_of(h, published)

    archived = archive(h, published)
    deliver(h)
    push_delivery.dispatch_pending(h.app.state.engine, h.settings)
    email_delivery.dispatch_one(h.app.state.engine, h.settings, h.seed['department_id'])

    assert sent_channels == []
    for role in ('staff', 'staff_b', 'approver', 'coordinator'):
        assert inbox(h, role) == [], role

    with transaction(h.app.state.engine) as db:
        outbox_row = db.scalar(select(m.Outbox).where(m.Outbox.event_key == 'publication:' + pub_id))
        assert outbox_row is not None and outbox_row.state == 'superseded'
        assert list(db.scalars(select(m.Notification.id))) == []
        assert list(db.scalars(select(m.PushDelivery.id))) == []
        assert list(db.scalars(select(m.EmailDelivery.id))) == []

    # Restoring after the rota's period is already over must not retroactively send a stale publish notice.
    freeze_clock(monkeypatch, aware('2026-10-13T09:00:00+02:00'))
    h.clients.clear()
    h.lifecycle(archived, 'restore')
    deliver(h)
    push_delivery.dispatch_pending(h.app.state.engine, h.settings)
    email_delivery.dispatch_one(h.app.state.engine, h.settings, h.seed['department_id'])

    assert sent_channels == []
    for role in ('staff', 'staff_b', 'approver', 'coordinator'):
        assert inbox(h, role) == [], role


def test_pwa_notification_reaches_blocks_archived_publication_notice(ready):  # noqa: F811
    h = ready
    staff_one = h.get('staff', '/api/me')['person_id']
    workspace = h.shift(h.workspace('Delivered then archived', '2026-10-05', '2026-10-12'),
                        *day(6, '08:00', '12:00'), people=[staff_one])['workspace']
    published = h.publish(workspace)['workspace']
    deliver(h)

    with transaction(h.app.state.engine) as db:
        note = db.scalar(select(m.Notification).where(
            m.Notification.identity_id == h.seed['identities']['staff'],
            m.Notification.title == 'Delivered then archived published',
        ))
        assert note is not None
        assert pwa.notification_reaches(db, note) is True
        note_id = note.id

    archive(h, published)

    with transaction(h.app.state.engine) as db:
        note = db.get(m.Notification, note_id)
        assert pwa.notification_reaches(db, note) is False
