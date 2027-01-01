"""A duty or delivery can involve people outside this reader's directory."""
import json
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.schedule_view import staff_department_shifts
from packages.domain.time import aware
from .clock_support import freeze_clock
from .governance_support import identity
from .test_email_api import notice, parsed, staff_address
from .test_events import event
from .test_people_picker import other_department_people
from .test_series_overlap_api import candidate, preview, reviewed, save, value_of

WINDOW = '/api/schedule/sessions?start=2026-10-01&end=2026-11-01'
HIDDEN = 'Synthetic outside assignee'
ADDRESS = 'elsewhere@example.test'
NOTE = 'Synthetic confidential note'
DAY = ('2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def department(request):
    return request.getfixturevalue(request.param)


def outsiders(h):
    with transaction(h.app.state.engine, write=True) as db:
        _, outside = other_department_people(db, h.seed['organisation_id'], HIDDEN)
        db.get(m.Person, outside).work_email = ADDRESS
        org = m.Organisation(name='Synthetic unrelated organisation')
        db.add(org)
        db.flush()
        _, foreign = other_department_people(db, org.id, 'Synthetic unrelated person')
        return outside, foreign


def shared_duty(h, *, paired=False):
    staff, colleague, _ = h.seed['people']
    outside, foreign = outsiders(h)
    dept = h.seed['department_id']
    with transaction(h.app.state.engine, write=True) as db:
        member = m.Membership(department_id=dept, person_id=outside,
                              category_id=h.seed['trainee_category' if paired else 'category'],
                              starts_on=date(2020, 1, 1))
        db.add_all([member, m.Eligibility(department_id=dept, person_id=outside, service_id=h.seed['services'][0],
                                          starts_on=date(2020, 1, 1))])
        db.flush()
        link = member.id
    lead = {'person_id': staff, 'start': DAY[0], 'end': DAY[1]}
    other = {'person_id': outside, 'start': DAY[0], 'end': DAY[1]}
    typ = None
    if paired:
        typ = h.configure('assignment_types', {
            'name': 'Synthetic supervised duty', 'starts_on': '2020-01-01',
            'definition': {'requirements': [{'minimum': 1}], 'supervision': {
                'trainee_category_ids': [h.seed['trainee_category']],
                'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1}}})['record']['id']
        lead['participation'] = 'supervisor'
        other.update(participation='trainee', supervisor_person_id=staff)
    shift = h.shift(h.workspace(), *DAY, people=[lead, colleague, other], typ=typ)
    publication_id = h.publish(shift['workspace'])['publication_id']
    with transaction(h.app.state.engine, write=True) as db:
        db.delete(db.get(m.Membership, link))
        assigned = {p.person_id: p for p in db.scalars(select(m.Assignment).where(
            m.Assignment.shift_id == shift['shift_id']))}
        return outside, foreign, assigned[outside].id, assigned[colleague].id, shift['shift_id'], publication_id


@pytest.mark.parametrize('everyone', [False, True])
def test_supervisor_reference_follows_department_scope_without_changing_the_duty(everyone):
    actor = SimpleNamespace(person_id='mine')
    rows = [{'id': 'own', 'person_id': 'mine', 'supervisor_person_id': 'supervisor'},
            {'id': 'paired', 'person_id': 'supervisor'}]
    duty = {'id': 'shift', 'participants': rows}
    for permitted in ({'mine'}, {'mine', 'supervisor'}):
        [shown] = staff_department_shifts(actor, [duty], {'shift': rows}, permitted=permitted, everyone=everyone)
        if 'supervisor' in permitted:
            assert shown['participants'] == rows
            assert 'staffing' not in shown
        else:
            assert shown['participants'] == [{'id': 'own', 'person_id': 'mine'}]
            assert shown['staffing'] == {'on_duty': 2, 'anonymous': 1}
        assert rows[0]['supervisor_person_id'] == 'supervisor' and len(rows) == 2


@pytest.mark.parametrize('paired', [False, True])
def test_staff_roster_counts_but_never_identifies_outside_colleagues(department, paired):
    h = department
    outside, _, hidden, visible, _, publication_id = shared_duty(h, paired=paired)
    staff, colleague, _ = h.seed['people']
    for everyone in (False, True):
        body = h.get('staff', WINDOW + ('&include_colleagues=true' if everyone else ''))
        [duty] = body['shifts']
        assert all(v not in json.dumps(body) for v in (outside, hidden, HIDDEN))
        assert duty['staffing'] == {'on_duty': 3, 'anonymous': 1}
        roster = duty['participants'] + duty.get('colleagues', [])
        assert {p['person_id'] for p in roster} == {staff, colleague}
        assert next(p['id'] for p in roster if p['person_id'] == colleague) == visible
    snapshot = h.get('staff', f'/api/publications/{publication_id}')['snapshot']
    assert all(v not in json.dumps(snapshot) for v in (outside, hidden, HIDDEN))
    assert snapshot['shifts'][0]['staffing'] == {'on_duty': 3, 'anonymous': 1}


def test_card_hides_nonmember_pair_and_blocks_unrelated_cards(department):
    h = department
    outside, foreign, hidden, *_ = shared_duty(h, paired=True)
    for role in ('coordinator', 'staff'):
        for pid in (outside, foreign):
            assert h.get(role, f'/api/people/{pid}/card', status=404)['error']['code'] == 'NOT_FOUND'
        card = h.get(role, f"/api/people/{h.seed['people'][0]}/card")
        [duty] = card['today'] + card['coming_up']
        assert all(v not in json.dumps(card) for v in (outside, hidden, HIDDEN))
        assert duty['team'][0]['display_name']
        assert any(p['display_name'] == 'A person in another department' for p in duty['team'])


def saved_series(h):
    row = reviewed(h, candidate(h))
    outside, foreign = outsiders(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).leave_reason_display = 'details'
        series = db.get(m.RecurringSeries, row['id'])
        row['definition'] = series.definition = {**series.definition, 'default_person_ids': [outside]}
        db.add(m.Availability(department_id=series.department_id, person_id=outside, kind='recorded_leave',
                              start=aware(DAY[0]), end=aware(DAY[1]), leave_type='Synthetic private type',
                              private_reason=NOTE, recorded_by=h.seed['identities']['coordinator']))
    return row, outside, foreign


def test_series_keeps_clash_and_saved_slot_without_disclosing_leave_or_allowing_new_picks(department):
    h = department
    row, outside, foreign = saved_series(h)
    result = h.get('coordinator', f"/api/series/{row['id']}/preview")
    [clash] = result['conflicts']
    assert clash['person_name'] == 'A person in another department'
    assert clash['code'] == 'UNAVAILABLE' and clash['label'] == 'Unavailable'
    assert not clash.get('leave') and NOTE not in json.dumps(result)
    value = {**value_of(row), 'name': 'Synthetic revised series'}
    proposal = preview(h, value, row, role='coordinator')
    # Coordinators can preview. Only administrators can write the recurring series catalogue.
    save(h, value, row, token=proposal['conflict_token'], role='coordinator', status=403)
    edited = save(h, value, row, token=proposal['conflict_token'])['record']
    assert edited['definition']['default_person_ids'] == [outside]
    for target, ident in ((None, outside), (edited, foreign)):
        value['definition']['default_person_ids'] = [ident]
        assert preview(h, value, target, role='coordinator', status=404)['error']['code'] == 'NOT_FOUND'


def mail_targets(h, kind):
    outside, _ = outsiders(h)
    staff = staff_address(h)
    unlinked = identity(h, 'bound-alone', ['staff'])
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Account(identity_id=unlinked, username='bound-alone', email='bound@example.test'))
    audience = {'person_ids': [outside, staff], 'roles': ['staff']}
    source = (event if kind == 'events' else notice)(h, audience=audience)
    return f"/api/{kind}/{source['id']}", outside, unlinked


@pytest.mark.parametrize('kind', ['content', 'events'])
def test_delivery_keeps_named_outsider_and_role_bound_unlinked_identity(department, kind):
    h = department
    path, outside, unlinked = mail_targets(h, kind)
    body = h.get('coordinator', path + '/email-preview')
    assert all(v not in json.dumps(body) for v in (outside, HIDDEN, ADDRESS))
    assert body['addresses'] == ['bound@example.test', 'work@example.test']
    assert {r['identity_id'] for r in body['recipients']} == {unlinked, h.seed['identities']['staff']}
    draft = parsed(h.client('coordinator').get(path + '/draft.eml'))
    assert {addr.addr_spec for addr in draft['Bcc'].addresses} == {*body['addresses'], ADDRESS}


@pytest.mark.parametrize('state', ['revoked', 'expired', 'future', 'active'])
def test_unlinked_mail_history_and_sender_require_a_live_local_role(department, monkeypatch, state):
    h = department
    # The department is already on October 3. The event takes place on October 4.
    freeze_clock(monkeypatch, aware('2026-10-02T22:30:00+00:00'))
    path, outside, unlinked = mail_targets(h, 'events')
    staff, dept = h.seed['identities']['staff'], h.seed['department_id']
    with transaction(h.app.state.engine, write=True) as db:
        binding = db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == unlinked))
        binding.revoked = state == 'revoked'
        if state == 'expired':
            binding.ends_on = date(2026, 10, 3)
        elif state in ('active', 'future'):
            binding.starts_on = date(2026, 10, 3 if state == 'active' else 4)
        # A live role elsewhere cannot restore access to this department's history.
        other = db.scalar(select(m.Membership.department_id).where(m.Membership.person_id == outside))
        db.add(m.RoleBinding(department_id=other, identity_id=unlinked, role='staff', starts_on=date(2020, 1, 1)))
        event_id = path.rsplit('/', 1)[1]
        occurrence = db.scalar(select(m.EventOccurrence).where(m.EventOccurrence.event_id == event_id))
        occurrence.data = {**occurrence.data, 'email_sender_identity_id': unlinked}
        parent = m.Outbox(department_id=dept, event_key=m.uid(), kind='event', payload={'event_id': event_id})
        db.add(parent)
        for recipient, address in ((staff, 'work@example.test'), (unlinked, 'bound@example.test')):
            child = m.Outbox(department_id=dept, event_key=m.uid(), kind='email', payload={})
            db.add(child)
            db.flush()
            db.add(m.EmailDelivery(department_id=dept, source_outbox_id=parent.id, outbox_id=child.id,
                                   event_occurrence_id=occurrence.id, identity_id=recipient, address=address,
                                   sender_mode='smtp', sender_identity_id=unlinked, state='sent', sent_at=m.now()))

    body = h.get('coordinator', path + '/email-preview')
    visible = {staff, unlinked} if state == 'active' else {staff}
    sender = unlinked if state == 'active' else None
    assert body['sender_identity_id'] == sender
    assert {r['identity_id'] for r in body['recipients']} == visible
    assert body['delivery_total'] == len(visible)
    assert {(d['identity_id'], d['sender_identity_id']) for d in body['email_deliveries']} == {
        (recipient, sender) for recipient in visible}
    if state != 'active':
        assert all(v not in json.dumps(body) for v in (unlinked, 'bound-alone', 'bound@example.test'))
    if state == 'future':
        draft = parsed(h.client('coordinator').get(path + '/draft.eml'))
        assert {a.addr_spec for a in draft['Bcc'].addresses} == {'bound@example.test', 'work@example.test', ADDRESS}
