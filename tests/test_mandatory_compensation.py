"""Synthetic planned credits, never attendance, payroll, eligibility or a second workload."""
from copy import deepcopy
from uuid import uuid4

import pytest
from pydantic import ValidationError

from packages.contracts.schemas import TypeDefinition
from packages.domain.compensation import compensation_rows
from .test_block_quotas import quota
from .test_date_sets_api import date_set, entry
from .test_duty_staffing_approval import PENDING, decide, definition
from .unit_seed import fast_publish, fast_workspace


def contract(dates, rate):
    return {'date_set_id': dates['id'], 'participation': 'staff', 'overtime_rate_bps': rate}


def duty(**definition):
    return {'name': 'Synthetic regular duty', 'starts_on': '2026-01-01', 'definition': definition}


@pytest.mark.parametrize('clear', [True, False])
def test_staffing_approval_preserves_contract_intent(h, clear):
    terms = contract(date_set(h), 14250)
    initial = duty(**definition(), programme_required=True, mandatory_compensation=terms)
    typ = h.configure('assignment_types', initial)['record']
    changes = {'mandatory_compensation': None, 'programme_required': False} if clear else {}
    edit = duty(**definition(minimum=1), **changes)
    saved = h.configure('assignment_types', edit, typ['id'], typ['revision'])
    pending, = h.get('approver', PENDING)['proposals']
    assert pending['current'] == typ
    active = decide(h, saved['staffing_proposal'])['record']
    assert pending['proposed']['definition']['mandatory_compensation'] == (None if clear else terms)
    assert active['revision'] == typ['revision'] + 1
    assert active['definition']['requirements'][0]['minimum'] == 1
    assert active['definition'].get('programme_required', False) is not clear
    if clear:
        assert 'mandatory_compensation' not in active['definition']
    else:
        assert active['definition']['mandatory_compensation'] == terms


def test_issued_contract_scoped_to_regular_work_and_frozen_at_publication(h):
    person, other = h.seed['people'][:2]
    eligibility = '/api/requests/overtime-eligibility?starts_on=2026-10-04&ends_on=2026-10-06'
    before = h.get('staff', eligibility)
    assert before['eligible'] is False and not before['offers']
    dates = date_set(h, entries=[entry(), entry(name='Another match')])
    terms = contract(dates, 13500)
    typ = h.configure('assignment_types', duty(mandatory_compensation=terms))['record']
    quota(h, amount=2, overtime='exclude')
    h.policy({'kind': 'min_rest', 'hours': 11})
    rota = h.shift(fast_workspace(h), typ=typ['id'], people=[person, other])['workspace']
    # The same people can work outside the contract dates. Both duties count, only the first earns credit.
    rota = h.shift(rota, '2026-10-06T08:00:00+02:00', '2026-10-06T11:00:00+02:00',
                   typ=typ['id'], people=[person, other])['workspace']
    pub = fast_publish(h, rota)['publication_id']
    path = '/api/reports/' + pub
    credits = path + '?format=compensation'
    report = h.get('coordinator', path)
    assert report['quotas']['rows'][0]['actual'] == 2
    assert report['overtime_marked_shifts'] == 0 and len(report['rows']) == 2
    assert all((r['scheduled_hours'], r['reserved_hours'], r['planned_overtime_hours'],
                r['assignments'], r['workload_credit']) == (7, 7, 0, 2, 7) for r in report['rows'])
    assert h.get('staff', eligibility) == before
    team = h.get('coordinator', credits)
    assert sorted(row['person_id'] for row in team['rows']) == sorted([person, other])
    own, = h.get('staff', credits)['rows']
    assert own in team['rows'] and own['person_id'] == person
    assert (own['scheduled_hours'], own['ordinary_rate_hours'], own['overtime_rate_bps']) == (4, 5.4, 13500)
    assert (own['type_revision'], own['date_set_revision']) == (typ['revision'], dates['revision'])
    assert h.get('coordinator', credits + '&person_id=' + person)['rows'] == [own]
    h.get('staff', credits + '&person_id=' + other, status=403)
    personal = h.get('staff', '/api/publications/' + pub)['snapshot']
    assert all('mandatory_compensation' not in shift['type_snapshot']['definition'] for shift in personal['shifts'])
    amendment = fast_workspace(h, 'Short rest', base=pub)
    edited = h.shift(amendment, '2026-10-04T14:00:00+02:00', '2026-10-04T17:00:00+02:00',
                     typ=typ['id'], people=[other])
    check = edited['validation']
    assert not check['valid']
    assert h.lifecycle(edited['workspace'], 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'
    assert any(f['code'] == 'MIN_REST' and f['severity'] == 'error' and f['detail']['actual_hours'] == 2
               for f in check['findings'])
    updated = h.configure('assignment_types', duty(mandatory_compensation=contract(dates, 18000)),
                          typ['id'], typ['revision'])['record']
    h.configure('date_sets', {'name': dates['name'], 'entries': [entry(first_day='2026-10-05')]},
                dates['id'], dates['revision'])
    assert h.get('coordinator', credits) == team
    assert h.get('coordinator', path)['quotas'] == report['quotas']
    assert updated['revision'] > typ['revision']


def test_amendment_replaces_credit_and_cancellation_removes_it(h):
    dates = date_set(h)
    typ = h.configure('assignment_types', duty(mandatory_compensation=contract(dates, 15000)))['record']
    pub = fast_publish(h, h.shift(fast_workspace(h), typ=typ['id'])['workspace'])['publication_id']

    def report(ident, status=200):
        return h.get('coordinator', f'/api/reports/{ident}?format=compensation', status=status)

    original, = report(pub)['rows']
    typ = h.configure('assignment_types', duty(mandatory_compensation=contract(dates, 12500)),
                      typ['id'], typ['revision'])['record']
    draft = fast_workspace(h, 'Corrected times', base=pub)
    copied, = h.detail(draft)['shifts']
    payload = {key: copied[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'attributes')}
    end = '2026-10-04T11:00:00+02:00'
    payload.update(workspace_id=draft['id'], shift_id=copied['id'], end=end, participants=[
        {'person_id': h.seed['people'][0], 'start': copied['start'], 'end': end}])
    changed = h.command('coordinator', 'shift.update', payload, revision=draft['revision'])['workspace']
    corrected = fast_publish(h, changed)['publication_id']
    assert report(pub, 409)['error']['code'] == 'PUBLICATION_NOT_CURRENT'
    row, = report(corrected)['rows']
    assert row['duty_lineage_id'] == original['duty_lineage_id']
    assert (row['type_revision'], row['scheduled_hours'], row['ordinary_rate_hours']) == (typ['revision'], 3, 3.75)
    draft = fast_workspace(h, 'Cancelled duty', base=corrected)
    copied, = h.detail(draft)['shifts']
    cancelled = h.command('coordinator', 'shift.action', {'workspace_id': draft['id'], 'shift_ids': [copied['id']],
                          'action': 'cancel', 'reason': 'Synthetic cancellation'}, revision=draft['revision'])['workspace']
    latest = fast_publish(h, cancelled)['publication_id']
    assert report(latest)['rows'] == []
    assert report(corrected, 409)['error']['code'] == 'PUBLICATION_NOT_CURRENT'


def test_explicit_clear_undo_and_department_date_references(h):
    dates = date_set(h)
    terms = contract(dates, 14625)
    h.configure('assignment_types', duty(mandatory_compensation=terms), role='coordinator', status=403)
    h.configure('assignment_types', duty(mandatory_compensation={**terms, 'date_set_id': str(uuid4())}), status=404)
    typ = h.configure('assignment_types', duty())['record']
    update = h.configure('assignment_types', duty(mandatory_compensation=terms), typ['id'], typ['revision'])
    updated = update['record']
    changed = h.configure('assignment_types', duty(session_units=2), typ['id'], updated['revision'])['record']
    assert changed['definition']['mandatory_compensation'] == terms
    empty = {'name': dates['name'], 'entries': []}
    assert h.configure('date_sets', empty, dates['id'], dates['revision'], status=409)['error']['code'] == 'DATE_SET_IN_USE'
    retired = {'name': dates['name'], 'entries': dates['entries'], 'active': False}
    assert h.configure('date_sets', retired, dates['id'], dates['revision'], status=409)['error']['code'] == 'DATE_SET_IN_USE'
    cleared = h.configure('assignment_types', update['previous_value'], typ['id'], changed['revision'])['record']
    assert 'mandatory_compensation' not in cleared['definition']
    h.configure('date_sets', retired, dates['id'], dates['revision'])
    h.configure('assignment_types', duty(mandatory_compensation=terms), typ['id'], cleared['revision'], status=422)


@pytest.mark.parametrize('rate', [0, -1, 1.5, '12500', True, None])
def test_no_implicit_or_coerced_rate(rate):
    with pytest.raises(ValidationError):
        TypeDefinition(mandatory_compensation=contract({'id': str(uuid4())}, rate))


def issued():
    dates = {'id': str(uuid4()), 'name': 'First day', 'department_id': 'd', 'revision': 3, 'active': True,
             'entries': [entry(last_day='2026-10-04')]}
    definition = {'mandatory_compensation': contract(dates, 12500)}
    person = str(uuid4())
    start, end = '2026-10-03T23:00:00Z', '2026-10-04T03:00:00Z'
    worker = {'person_id': person, 'participation': 'staff', 'overtime': False, 'start': start, 'end': end,
              'segments': [{'start': start, 'end': '2026-10-04T00:00:00Z'},
                           {'start': '2026-10-04T00:30:00Z', 'end': end}]}
    shift = {'id': 'duty', 'start': start, 'end': end, 'assignment_type_id': 't', 'type_revision': 2,
             'type_snapshot': {'id': 't', 'department_id': 'd', 'revision': 2, 'definition': definition},
             'participants': [worker]}
    return {'workspace': {'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}, 'timezone': 'Etc/GMT-2',
            'date_sets': {dates['id']: dates}, 'people': {person: {}}, 'shifts': [shift]}


def test_local_day_segments_and_no_implicit_mandatory_assignments():
    snapshot = issued()
    before = deepcopy(snapshot)
    row, = compensation_rows(snapshot, 'd')
    assert (row['scheduled_hours'], row['ordinary_rate_hours']) == (3.5, 4.375)
    assert snapshot == before
    shift, = snapshot['shifts']
    assert not compensation_rows({**snapshot, 'timezone': 'UTC'}, 'd')
    for changes in ({'closed': True}, {'cancelled': True}, {'type_snapshot': {'definition': {}}}):
        assert not compensation_rows({**snapshot, 'shifts': [{**shift, **changes}]}, 'd')
    for changes in ({'participation': 'trainee'}, {'overtime': True}):
        other = {**shift, 'participants': [{**shift['participants'][0], **changes}]}
        assert not compensation_rows({**snapshot, 'shifts': [other]}, 'd')


def test_no_partial_credits_for_unresolved_or_conflicting_evidence():
    snapshot = issued()
    shift, = snapshot['shifts']
    for changes in ({'id': 'second'}, {'type_revision': 3}, {'lineage_id': 'duty'}):
        with pytest.raises(ValueError):
            compensation_rows({**snapshot, 'shifts': [shift, {**shift, **changes}]}, 'd')
    with pytest.raises(ValueError):
        compensation_rows(snapshot, 'other')
    next(iter(snapshot['date_sets'].values()))['department_id'] = 'other'
    with pytest.raises(ValueError):
        compensation_rows(snapshot, 'd')


@pytest.mark.parametrize('settings', [{'purpose': 'protected', 'requirements': []},
                                      {'purpose': 'group'}, {'extra_cover': True}])
def test_extra_cover_and_non_staffed_types_cannot_declare_mandatory_compensation(settings):
    with pytest.raises(ValidationError, match='Mandatory compensation requires'):
        TypeDefinition(**settings, mandatory_compensation=contract({'id': str(uuid4())}, 14000))
