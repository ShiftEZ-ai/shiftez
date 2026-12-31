"""A duty or delivery can involve people outside this reader's directory."""
import json
from datetime import date

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.time import aware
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
        member = m.Membership(department_id=dept, person_id=outside, category_id=h.seed['category'],
                              starts_on=date(2020, 1, 1))
        db.add_all([member, m.Eligibility(department_id=dept, person_id=outside, service_id=h.seed['services'][0],
                                          starts_on=date(2020, 1, 1))])
        db.flush()
        link = member.id
    other = {'person_id': outside, 'start': DAY[0], 'end': DAY[1]}
    if paired:
        other['supervisor_person_id'] = staff
    shift = h.shift(h.workspace(), *DAY, people=[staff, colleague, other])
    h.publish(shift['workspace'])
    with transaction(h.app.state.engine, write=True) as db:
        db.delete(db.get(m.Membership, link))
        assigned = {p.person_id: p for p in db.scalars(select(m.Assignment).where(
            m.Assignment.shift_id == shift['shift_id']))}
        return outside, foreign, assigned[outside].id, assigned[colleague].id, shift['shift_id']


@pytest.mark.parametrize('paired', [False, True])
def test_staff_roster_counts_but_never_identifies_outside_colleagues(department, paired):
    h = department
    outside, _, hidden, visible, _ = shared_duty(h, paired=paired)
    staff, colleague, _ = h.seed['people']
    for everyone in (False, True):
        body = h.get('staff', WINDOW + ('&include_colleagues=true' if everyone else ''))
        [duty] = body['shifts']
        assert all(v not in json.dumps(body) for v in (outside, hidden, HIDDEN))
        assert duty['staffing']['on_duty'] == 3
        roster = duty['participants'] + duty.get('colleagues', [])
        assert {p['person_id'] for p in roster} == {staff, colleague}
        assert next(p['id'] for p in roster if p['person_id'] == colleague) == visible


def test_card_hides_nonmember_pair_and_blocks_unrelated_cards(department):
    h = department
    outside, foreign, hidden, _, _ = shared_duty(h, paired=True)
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
    edited = save(h, value, row, token=proposal['conflict_token'], role='coordinator')['record']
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
