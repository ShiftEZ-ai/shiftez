"""A request notice says for which days, where the request stands now and whether it waits for the reader. It is worked out
when the Inbox is read, only for whoever could open the request in Requests at that moment, and is never stored or sent."""
from datetime import timedelta
import json

import pytest

from apps.api import models as m
from apps.api.db import transaction
from .outbox_support import process_one_after_undo
from .test_residency import REASON, _residency_sqlite_pool, h, plan, r  # noqa: F401

DAYS = ('2026-10-05T00:00:00+02:00', '2026-10-07T00:00:00+02:00')


def deliver(h):
    while process_one_after_undo(h.app.state.engine):
        pass


def ask(h, kind='leave', **more):
    return h.command('staff', 'request.create', {'person_id': h.seed['people'][0], 'kind': kind, 'start': DAYS[0], 'end': DAYS[1],
                                                 'private_reason': 'Synthetic private reason', **more})['record']


def hold(h, role):
    """The same notice in the reader's Inbox, whoever it was first meant for: what it says is decided at reading."""
    with transaction(h.app.state.engine, write=True) as db:
        event = db.query(m.Outbox).filter_by(kind='request').one()
        me = h.seed['identities'][role]
        if not db.query(m.Notification).filter_by(outbox_id=event.id, identity_id=me).count():
            db.add(m.Notification(outbox_id=event.id, identity_id=me, title='New leave request', message='Stored words'))


def read(h, role):
    note, = [n for n in h.get(role, '/api/notifications')['notifications'] if n['kind'] == 'request']
    assert note['title'] and 'Synthetic private reason' not in json.dumps(note)
    return note


@pytest.mark.parametrize('role,decides', [('staff', False), ('coordinator', False), ('approver', True)])
def test_whoever_may_open_the_request_reads_its_days_and_whether_it_waits_for_them(h, role, decides):
    asked = ask(h)
    deliver(h)
    hold(h, role)
    assert asked['id'] in [x['id'] for x in h.get(role, '/api/requests/all')['items']]
    start, end = (asked[k].replace('+00:00', 'Z') for k in ('start', 'end'))
    assert read(h, role)['request'] == {'start': start, 'end': end, 'stage': 'waiting', 'sent': True, 'decide': decides}


def test_somebody_who_cannot_open_the_request_keeps_the_stored_words(h):
    ask(h)
    deliver(h)
    with transaction(h.app.state.engine, write=True) as db:  # a colleague with a sign-in of their own
        db.get(m.Identity, h.seed['identities']['staff']).person_id = h.seed['people'][1]
    for role in ('auditor', 'staff', 'operator'):
        hold(h, role)
        assert read(h, role)['request'] is None, role


def test_an_overtime_offer_waits_for_the_coordinator_and_says_no_span(h):
    with transaction(h.app.state.engine, write=True) as db:
        row = m.RequestRecord(department_id=h.seed['department_id'], created_by=h.seed['identities']['staff'], person_id=h.seed['people'][0],
                              kind='overtime_availability', start=m.now(), end=m.now() + timedelta(days=9), private_reason='', details={})
        db.add(row)
        db.flush()
        db.add(m.Outbox(department_id=h.seed['department_id'], event_key='request:' + row.id, kind='request', state='available_in_app',
                        payload={'request_id': row.id, 'request_status': 'submitted', 'request_kind': row.kind}))
    for role, decides in (('coordinator', True), ('approver', False), ('staff', False)):
        hold(h, role)
        assert read(h, role)['request'] == {'start': None, 'end': None, 'stage': 'waiting', 'sent': True, 'decide': decides}, role


def test_a_programme_lead_reads_the_days_of_their_own_programme_only(r):
    h, _programme, cohort, types, people, blocks = r
    rotation = next(x for x in plan(h, cohort, people, blocks)['created'] if x['person_id'] == people[0] and x['starts_on'] == '2026-10-01')
    h.command('staff', 'rotation.request_change', {'rotation_id': rotation['id'], 'rotation_type_id': types[1]['id'], 'starts_on': '2026-10-01',
                                                   'ends_on': '2026-10-20', 'private_reason': REASON})
    deliver(h)
    hold(h, 'programme_lead')
    inside = read(h, 'programme_lead')['request']
    assert (inside['stage'], inside['decide'], inside['start'][:10] <= '2026-10-01') == ('waiting', True, True)
    with transaction(h.app.state.engine, write=True) as db:  # they lead no programme any more
        me = db.get(m.Identity, h.seed['identities']['programme_lead']).person_id
        db.query(m.ProgrammeMembership).filter_by(person_id=me).delete()
    assert read(h, 'programme_lead')['request'] is None


def test_a_role_taken_away_takes_the_days_with_it(h):
    ask(h)
    deliver(h)
    assert read(h, 'approver')['request']['decide'] is True
    with transaction(h.app.state.engine, write=True) as db:
        for binding in db.query(m.RoleBinding).filter_by(identity_id=h.seed['identities']['approver']):
            binding.role = 'auditor'
    held = read(h, 'approver')
    assert held['request'] is None and held['title'].startswith('New leave request')


@pytest.mark.parametrize('decision,by,stage', [('withdraw', 'staff', 'withdrawn'), ('approve', 'approver', 'approved'), ('reject', 'approver', 'declined')])
def test_the_same_notice_says_where_the_request_stands_now(h, decision, by, stage):
    asked = ask(h)
    deliver(h)
    before = read(h, 'approver')
    h.command(by, 'request.decide', {'decision': decision, 'reason': 'Synthetic decision'}, asked['id'], asked['revision'])
    now = next(n for n in h.get('approver', '/api/notifications')['notifications'] if n['id'] == before['id'])
    assert (now['request']['stage'], now['request']['decide'], now['request']['sent']) == (stage, False, True)


def test_nothing_about_the_days_is_stored_with_the_notice_or_sent(h):
    ask(h)
    deliver(h)
    assert read(h, 'approver')['request']['start'].startswith('2026-10-04')  # midnight of the 5th, in UTC
    with transaction(h.app.state.engine) as db:
        event = db.query(m.Outbox).filter_by(kind='request').one()
        said = json.dumps([event.payload, *[[n.title, n.message] for n in db.query(m.Notification).filter_by(outbox_id=event.id)]])
    for day in ('2026-10-0', 'Oct'):
        assert day not in said, said
    from apps.worker.main import describe
    with transaction(h.app.state.engine) as db:  # the words of a push message and an email come from here
        words = ' '.join(describe(db, db.query(m.Outbox).filter_by(kind='request').one(), None, db.get(m.Identity, h.seed['identities']['approver'])))
    assert 'Oct' not in words and '2026' not in words


def test_a_removed_person_leaves_no_days_behind(h):
    person = h.configure('people', {'display_name': 'Synthetic leaver'}, role='coordinator')['record']
    h.command('coordinator', 'request.create', {'person_id': person['id'], 'kind': 'leave', 'start': DAYS[0], 'end': DAYS[1],
                                                 'private_reason': 'Synthetic private reason'})
    deliver(h)
    assert read(h, 'approver')['request']['stage'] == 'waiting'
    left = h.configure('people', {'display_name': 'Synthetic leaver', 'active': False}, person['id'], person['revision'], role='coordinator')['record']
    h.command('admin', 'person.anonymise', {'reason': 'Synthetic removal'}, left['id'], left['revision'])
    note = read(h, 'approver')
    assert note['request'] is None and 'Synthetic leaver' not in note['title']
