"""A duty or delivery can involve people outside this reader's directory."""
import json
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import schedule_view
from packages.domain.time import aware
from .clock_support import freeze_clock
from .governance_support import identity
from .test_email_api import notice, parsed, settings, staff_address
from .test_events import event, input_of, occurrences, repeat
from .test_people_picker import other_department_people
from .test_score_check_benchmark import imported
from .test_series_overlap_api import candidate, preview, reviewed, save, value_of
from .test_series_reconciliation import edit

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


def temporary_membership(h, outside, *, paired=False):
    dept = h.seed['department_id']
    with transaction(h.app.state.engine, write=True) as db:
        member = m.Membership(department_id=dept, person_id=outside,
                              category_id=h.seed['trainee_category' if paired else 'category'],
                              starts_on=date(2020, 1, 1))
        db.add_all([member, m.Eligibility(department_id=dept, person_id=outside, service_id=h.seed['services'][0],
                                          starts_on=date(2020, 1, 1))])
        db.flush()
        return member.id


def shared_duty(h, *, paired=False):
    staff, colleague, _ = h.seed['people']
    outside, foreign = outsiders(h)
    link = temporary_membership(h, outside, paired=paired)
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
        [shown] = schedule_view.staff_department_shifts(actor, [duty], {'shift': rows}, permitted=permitted, everyone=everyone)
        if 'supervisor' in permitted:
            assert shown['participants'] == rows
            assert 'staffing' not in shown
        else:
            assert shown['participants'] == [{'id': 'own', 'person_id': 'mine'}]
            assert shown['staffing'] == {'on_duty': 2, 'anonymous': 1}
        assert rows[0]['supervisor_person_id'] == 'supervisor' and len(rows) == 2


@pytest.mark.parametrize('paired', [False, True])
def test_staff_roster_counts_but_never_identifies_outside_colleagues(department, paired, monkeypatch):
    h = department
    outside, _, hidden, visible, _, publication_id = shared_duty(h, paired=paired)
    staff, colleague, _ = h.seed['people']
    client = h.client('staff')
    for everyone in (False, True):
        path = WINDOW + ('&include_colleagues=true' if everyone else '')
        # v12 already shipped booking-aware lead marks, before department redaction.
        with monkeypatch.context() as old:
            old.setattr(schedule_view, '_SESSIONS_ETAG_VERSION', 'v12')
            previous = client.get(path).headers['etag']
        refreshed = client.get(path, headers={'If-None-Match': previous})
        assert refreshed.status_code == 200 and refreshed.headers['etag'] != previous
        assert client.get(path, headers={'If-None-Match': refreshed.headers['etag']}).status_code == 304
        body = refreshed.json()
        [duty] = body['shifts']
        assert all(v not in json.dumps(body) for v in (outside, hidden, HIDDEN))
        assert duty['staffing'] == {'on_duty': 3, 'anonymous': 1}
        roster = duty['participants'] + duty.get('colleagues', [])
        assert {p['person_id'] for p in roster} == {staff, colleague}
        assert next(p['id'] for p in roster if p['person_id'] == colleague) == visible
    snapshot = h.get('staff', f'/api/publications/{publication_id}')['snapshot']
    assert all(v not in json.dumps(snapshot) for v in (outside, hidden, HIDDEN))
    assert snapshot['shifts'][0]['staffing'] == {'on_duty': 3, 'anonymous': 1}


def test_staff_amendment_omits_prior_assignees_without_changing_scoring_evidence(department):
    h = department
    outside, _ = outsiders(h)
    link = temporary_membership(h, outside)
    original = h.publish(h.shift(h.workspace(), *DAY, people=[outside])['workspace'])['publication_id']
    draft = imported(h, original)
    [shift] = h.detail(draft)['shifts']
    staff = h.seed['people'][0]
    changed = edit(h, draft, shift, participants=[{'person_id': staff, 'start': DAY[0], 'end': DAY[1]}])
    amended = h.publish(changed)['publication_id']
    with transaction(h.app.state.engine, write=True) as db:
        db.delete(db.get(m.Membership, link))
        frozen = db.get(m.Publication, amended).snapshot['score_baseline']
    assert frozen['publication_id'] == original
    assert [row['person_id'] for row in frozen['assignments']] == [outside]
    path = f'/api/publications/{amended}'
    body = h.get('staff', path)
    assert 'score_baseline' not in body['snapshot']
    assert outside not in json.dumps(body) and HIDDEN not in json.dumps(body)
    assert set(body['snapshot']['people']) == {staff}
    assert h.get('coordinator', path)['snapshot']['score_baseline'] == frozen
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Publication, amended).snapshot['score_baseline'] == frozen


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


def mail_targets(h, kind, **values):
    outside, _ = outsiders(h)
    staff = staff_address(h)
    unlinked = identity(h, 'bound-alone', ['staff'])
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Account(identity_id=unlinked, username='bound-alone', email='bound@example.test'))
    audience = {'person_ids': [outside, staff], 'roles': ['staff']}
    source = (event if kind == 'events' else notice)(h, audience=audience, **values)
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


def test_combined_draft_uses_matching_occurrence_overrides_and_all_recipients(department):
    h = department
    settings(h, smtp_enabled=True, smtp_host='127.0.0.1', sender_address='department@example.test',
             m365_enabled=True, m365_tenant_id='tenant.example', m365_client_id='client')
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Account(identity_id=h.seed['identities']['coordinator'], username='organiser',
                         email='organiser@example.test'))
    path, _, _ = mail_targets(h, 'events', email_sender='smtp', repeat=repeat(), repeat_until='2026-10-12')
    rows = occurrences(h)
    assert len(rows) == 2
    for mode, sender in [('smtp', 'department@example.test'), ('microsoft', 'organiser@example.test')]:
        if mode == 'microsoft':
            for row in rows:
                h.command('coordinator', 'event.occurrence.update', {
                    'value': input_of(row['data'], email_sender=mode), 'reason': 'Use my mailbox'},
                    row['id'], row['revision'])
        assert h.get('coordinator', path + '/email-preview')['sender_mode'] == mode
        mail = parsed(h.client('coordinator').get(path + '/draft.eml'))
        assert [a.addr_spec for a in mail['From'].addresses] == [sender]
        assert {a.addr_spec for a in mail['Bcc'].addresses} == {'bound@example.test', 'work@example.test', ADDRESS}
        assert len(list(mail.iter_attachments())) == len(rows)


@pytest.mark.parametrize('linked', [False, True])
@pytest.mark.parametrize('state', ['revoked', 'expired', 'future', 'disabled', 'active'])
def test_mail_history_and_sender_require_a_live_local_role(department, monkeypatch, state, linked):
    h = department
    # The department is already on October 3. The event takes place on October 4.
    freeze_clock(monkeypatch, aware('2026-10-02T22:30:00+00:00'))
    path, outside, bound = mail_targets(h, 'events')
    staff, dept = h.seed['identities']['staff'], h.seed['department_id']
    with transaction(h.app.state.engine, write=True) as db:
        sign_in = db.get(m.Identity, bound)
        sign_in.disabled = state == 'disabled'
        if linked:
            person = m.Person(organisation_id=h.seed['organisation_id'], display_name='Synthetic linked recipient')
            db.add(person)
            db.flush()
            sign_in.person_id = person.id
        linked_person_id = sign_in.person_id
        binding = db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == bound))
        binding.revoked = state == 'revoked'
        if state == 'expired':
            binding.ends_on = date(2026, 10, 3)
        elif state in ('active', 'future'):
            binding.starts_on = date(2026, 10, 3 if state == 'active' else 4)
        # A live role elsewhere cannot restore access to this department's history.
        other = db.scalar(select(m.Membership.department_id).where(m.Membership.person_id == outside))
        db.add(m.RoleBinding(department_id=other, identity_id=bound, role='staff', starts_on=date(2020, 1, 1)))
        event_id = path.rsplit('/', 1)[1]
        occurrence = db.scalar(select(m.EventOccurrence).where(m.EventOccurrence.event_id == event_id))
        occurrence.data = {**occurrence.data, 'email_sender': 'microsoft', 'email_sender_identity_id': bound}
        parent = m.Outbox(department_id=dept, event_key=m.uid(), kind='event', payload={'event_id': event_id})
        db.add(parent)
        for recipient, address in ((staff, 'work@example.test'), (bound, 'bound@example.test')):
            child = m.Outbox(department_id=dept, event_key=m.uid(), kind='email', payload={})
            db.add(child)
            db.flush()
            db.add(m.EmailDelivery(department_id=dept, source_outbox_id=parent.id, outbox_id=child.id,
                                   event_occurrence_id=occurrence.id, identity_id=recipient, address=address,
                                   person_id=linked_person_id if recipient == bound else h.seed['people'][0],
                                   sender_mode='microsoft', sender_identity_id=bound, state='sent', sent_at=m.now()))

    body = h.get('coordinator', path + '/email-preview')
    visible = {staff, bound} if state == 'active' else {staff}
    sender = bound if state == 'active' else None
    assert body['sender_identity_id'] == sender
    assert {r['identity_id'] for r in body['recipients']} == visible
    assert body['delivery_total'] == len(visible)
    assert {(d['identity_id'], d['sender_identity_id']) for d in body['email_deliveries']} == {
        (recipient, sender) for recipient in visible}
    if state != 'active':
        hidden = {bound, linked_person_id, 'bound-alone', 'bound@example.test', 'Synthetic linked recipient'} - {None}
        assert all(v not in json.dumps(body) for v in hidden)
        assert body['message'].startswith('Select your own mailbox')
    if state == 'future':
        draft = parsed(h.client('coordinator').get(path + '/draft.eml'))
        assert {a.addr_spec for a in draft['Bcc'].addresses} == {'bound@example.test', 'work@example.test', ADDRESS}
