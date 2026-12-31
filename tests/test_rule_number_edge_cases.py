"""Issue #4383 follow-ups: disjoint quota-block dates and removing a multi-leaver line."""
from datetime import date

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .test_advice_only import ADVICE, store
from .test_mandatory_number import NONE, NUMBER, RULE, WEEK, before, number, offer, personal, refused  # noqa: F401
from .test_rule_catalogue_api import approve, line, person, propose

DISJOINT_CASES = [
    pytest.param('2027-02-01', '2027-03-01', '2026-10-01', '2027-01-01', id='starts_after_block_end'),
    pytest.param('2027-01-01', '2027-02-01', '2026-10-01', '2027-01-01', id='starts_on_block_end'),
    pytest.param('2026-09-01', '2026-10-15', '2026-11-01', '2027-01-01', id='ends_before_block_start'),
    pytest.param('2026-09-01', '2026-11-01', '2026-11-01', '2027-01-01', id='ends_on_block_start'),
]


def quota_line(value, starts_on, ends_on, block_start, block_end, *, level='mandatory', who=None):
    settings = {'block_quota': {'metric': 'duties', 'window_alignment': 'rolling',
                                'starts_on': block_start, 'ends_on': block_end}}
    return line(numbers={'max': {'value': value, 'level': level}}, starts_on=starts_on, ends_on=ends_on,
                settings=settings, who=who)


def disjoint_refused(error):
    assert (error['code'], error['message']) == ('RULE_NUMBER_MISSING', f'{s.DATES_NEVER_MEET} {s.DATES_NEVER_MEET_FIX}')


def multi_person(*person_ids):
    return {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': list(person_ids)}]}


# Point 2: a line whose own dates and quota block never meet ------

@pytest.mark.parametrize('line_start,line_end,block_start,block_end', DISJOINT_CASES)
def test_disjoint_quota_line_alone_is_refused_warned_and_noticed_with_its_own_words(
        h, before, line_start, line_end, block_start, block_end):  # noqa: F811
    bad = quota_line(5, line_start, line_end, block_start, block_end)
    checked = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check',
                                           json={'catalogue_version': 2, 'lines': [bad], 'on': True}).json()
    assert {'kind': 'no_number', 'message': s.DATES_NEVER_MEET} in checked['warnings']
    disjoint_refused(offer(h, [bad], status=422, catalogue_id='workload_limit'))

    # A proposal created before the fix cannot be approved, and one already stored is named and can be fixed or retired.
    waiting = before(offer, h, [bad], catalogue_id='workload_limit')
    disjoint_refused(h.command('approver', 'policy.activate', {'reason': 'Review'},
                               waiting['id'], waiting['revision'], status=422)['error'])
    row = before(lambda: approve(h, waiting))
    [said] = h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices']
    assert (said['rule_id'], said['effect'], said['message'], said['correction']) == (
        row['id'], 'no_number', s.DATES_NEVER_MEET, s.DATES_NEVER_MEET_FIX)

    # Retiring works and restoring the broken rule is refused; giving overlapping dates fixes it and clears notices.
    gone = h.command('approver', 'policy.retire', {'reason': 'Applies on no day'}, row['id'], row['revision'])['record']
    assert h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices'] == []
    disjoint_refused(h.command('approver', 'policy.restore', {'reason': 'Undo'},
                               gone['id'], gone['revision'], status=422)['error'])
    fixed = approve(h, offer(h, [quota_line(5, block_start, block_end, block_start, block_end)],
                             catalogue_id='workload_limit'))
    assert fixed['status'] == 'active'
    assert h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices'] == []


def test_disjoint_quota_line_cannot_support_no_limit_exception_or_hide_advice_only(h, before):  # noqa: F811
    bad = quota_line(5, '2027-02-01', '2027-03-01', '2026-10-01', '2027-01-01')
    exception = line(numbers=NONE, settings=WEEK, who=person(h.seed['people'][0]))
    disjoint_refused(offer(h, [bad, exception], status=422, catalogue_id='workload_limit'))

    # A stored disjoint rule can be fixed in place by replacing it with overlapping dates.
    stored = before(lambda: approve(h, offer(h, [bad], catalogue_id='workload_limit')))
    valid = quota_line(5, '2026-10-01', '2027-01-01', '2026-10-01', '2027-01-01')
    row = approve(h, offer(h, [valid, exception], stored, catalogue_id='workload_limit'))
    assert row['status'] == 'active'
    assert h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices'] == []

    # Beside mandatory "No limit" and an advisory number, the disjoint mandatory line does not hide advice_only.
    everyone_none = line(numbers=NONE, settings=WEEK)
    one_advice = line(numbers=ADVICE, settings=WEEK, who=person(h.seed['people'][0]))
    checked = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check',
                                           json={'catalogue_version': 2, 'lines': [bad, everyone_none, one_advice], 'on': True}).json()
    assert [w for w in checked['warnings'] if w['kind'] in ('advice_only', 'no_number')] == [
        {'kind': 'advice_only', 'message': s.ADVICE_ONLY}]


def test_disjoint_quota_line_cannot_back_or_form_a_personal_limit(h, before):  # noqa: F811
    bad = quota_line(5, '2027-02-01', '2027-03-01', '2026-10-01', '2027-01-01')
    # Stored department rule whose only numbered line is disjoint cannot back a personal "No limit" exception.
    dept_id = store(h, {'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2, 'on': True,
                        'settings': {}, 'lines': [bad]}, name='Disjoint dept workload')
    refused(h.command('coordinator', 'person.workload.propose', personal(h, NONE), status=422)['error'])
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, dept_id)
        row.status, row.active = 'retired', False
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    # Even with a valid department workload rule in force, a personal limit whose own dates and block never meet is refused,
    # and one stored before the fix is still reported on both the person's page and the Rules page.
    approve(h, offer(h, [line(numbers=number('max', 5), settings=WEEK)], catalogue_id='workload_limit'))
    body = {'kind': 'workload', 'catalogue_id': 'workload_limit', 'catalogue_version': 2,
            'person_id': h.seed['people'][0], 'reason': 'Disjoint personal limit', 'line': bad}
    disjoint_refused(h.command('coordinator', 'person.workload.propose', body, status=422)['error'])
    fact = before(lambda: h.command('coordinator', 'person.workload.propose', body)['fact'])
    fact = before(lambda: h.command('approver', 'person.workload.activate', {'reason': 'Review'},
                                    fact['id'], fact['revision'])['fact'])
    for path in (f"/api/people/{h.seed['people'][0]}/scheduling-facts", '/api/rules/catalogue?version=2'):
        [said] = h.get('coordinator', path)['rule_notices']
        assert (said['rule_id'], said['effect'], said['message'], said['correction']) == (
            fact['id'], 'no_number', s.DATES_NEVER_MEET, s.DATES_NEVER_MEET_FIX), path


# Point 4a: removing a line naming 2+ people who have all left ------

def _multi_leaver_rule(h, entry, *, count=2, ends=None, starts_on='2026-12-01', future_for=None, placement_for=None):
    people = h.seed['people'][:count]
    version = 1 if entry == 'duties_per_week' else 2
    kept = line(who=multi_person(*people), numbers=NUMBER, starts_on=starts_on, ends_on='2027-01-01')
    current = approve(h, propose(h, entry, [kept], catalogue_version=version)['record'])
    workspace = None
    if placement_for is not None:
        workspace = h.workspace('December placements', '2026-12-01', '2027-01-01')
        workspace = h.shift(workspace, start='2026-12-06T08:00:00+02:00',
                            end='2026-12-06T12:00:00+02:00', people=[])['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        for pid, end in zip(people, ends, strict=True):
            for row in db.scalars(select(m.Membership).where(m.Membership.person_id == pid)):
                row.ends_on = date.fromisoformat(end) if end else None
        if future_for is not None:
            db.add(m.Membership(department_id=h.seed['department_id'], person_id=people[future_for],
                                category_id=h.seed['category'], starts_on=date(2026, 12, 15), ends_on=date(2027, 1, 15)))
        if placement_for is not None:
            shift = db.scalar(select(m.Shift).where(m.Shift.workspace_id == workspace['id']))
            db.add(m.Assignment(shift_id=shift.id, person_id=people[placement_for],
                                start=shift.start, end=shift.end, participation='staff'))
    return current, version


@pytest.mark.parametrize('entry', [RULE, 'duties_per_week'])
@pytest.mark.parametrize('count', [2, 3])
def test_removing_line_naming_only_people_who_have_all_left_is_allowed(h, entry, count):
    current, version = _multi_leaver_rule(h, entry, count=count, ends=['2026-11-30'] * count)
    workspace = h.workspace('December rota', '2026-12-01', '2027-01-01')
    pending = propose(h, entry, [], 200, current['revision'], policy_id=current['id'], catalogue_version=version)['record']
    # Rota check behaviour for a multi-person line stays unchanged (tests/test_ended_person_rule_effects.py).
    review = h.get('approver', f"/api/policies/{pending['id']}/review")
    assert [row['workspace_id'] for row in review['effect']] == [workspace['id']]
    # Declining and undoing the decline, and approving, all succeed.
    declined = h.command('approver', 'policy.decline', {'reason': 'Wait'}, pending['id'], pending['revision'])['record']
    restored = h.command('approver', 'policy.restore_proposal', {'reason': 'Undo'}, declined['id'], declined['revision'])['record']
    activated = approve(h, restored)
    assert activated['status'] == 'active' and activated['definition']['rule']['lines'] == []


@pytest.mark.parametrize('case,kwargs', [
    ('one_active', {'ends': ['2026-11-30', '2027-01-01']}),
    ('one_open_end', {'ends': ['2026-11-30', None]}),
    ('one_future_membership', {'ends': ['2026-11-30', '2026-11-30'], 'future_for': 1}),
    ('one_saved_placement', {'ends': ['2026-11-30', '2026-11-30'], 'placement_for': 1}),
    ('line_started_before_leaving', {'ends': ['2026-11-30', '2026-11-30'], 'starts_on': '2026-11-01'}),
])
def test_removing_multi_person_line_stays_refused_if_anyone_is_still_covered(h, case, kwargs):
    current, version = _multi_leaver_rule(h, RULE, count=2, **kwargs)
    error = propose(h, RULE, [], 422, current['revision'], policy_id=current['id'], catalogue_version=version)['error']
    refused(error)
