"""Period supervision counts trainee attendances across eligible supervisors."""

import pytest

from packages.contracts.schemas import PolicyDefinition, TypeDefinition
from packages.domain.validation import evaluate
from tests.golden_checks import place
from tests.test_validation_score_wave2_equivalence import _id, _rich_department


def _policy(data, rule, severity='mandatory', **scope):
    definition = PolicyDefinition(rule=rule, scope=scope, severity=severity)
    return {'id': _id(rule['kind']), 'name': rule['kind'], 'kind': rule['kind'], 'revision': 1,
            'department_id': data['department']['id'], 'status': 'active', 'active': True,
            'starts_on': '2020-01-01', 'ends_on': None, 'definition': definition.model_dump(mode='json')}


def _rounds(within='rota', severity='mandatory', *, days=2, mode='round_robin', **settings):
    data = _rich_department(n_people=4, n_days=days, shifts_per_day=1, include_rot_leave=False)
    first, second, trainee, other = data['people']
    rank, skill = _id('trainee'), _id('supervision')
    data['categories'][rank] = {'id': rank, 'active': True}
    data['capabilities'][skill] = {'id': skill, 'active': True}
    for row in data['memberships']:
        if row['person_id'] in (trainee, other):
            row['category_id'] = rank
    data['grants'] = [{'id': _id(pid), 'person_id': pid, 'capability_id': skill, 'service_id': None,
                       'department_id': data['department']['id'], 'starts_on': '2020-01-01'}
                      for pid in (first, second)]
    definition = TypeDefinition(requirements=[{'minimum': 1, 'maximum': 4}], supervision={
        'trainee_category_ids': [rank], 'capability_id': skill,
        'trainees_per_supervisor': None, 'require_pairing': True,
    }).model_dump(mode='json')
    [duty_type] = data['types'].values()
    duty_type['definition'] = definition
    for shift in data['shifts']:
        shift['type_snapshot']['definition'] = definition
        place(data, shift['id'], [first, second, {'person_id': trainee, 'supervisor_person_id': first}])
    data['policies'] = [_policy(data, {'kind': 'spread_evenly', 'mode': mode, 'within': within, **settings}, severity)]
    return data


@pytest.mark.parametrize('within', ['week', 'calendar_week', 'rota'])
@pytest.mark.parametrize('severity', ['mandatory', 'advisory'])
def test_repeat_trainee_counts_once_per_session(within, severity):
    data = _rounds(within, severity)
    first, second, *_ = data['people']
    check = evaluate(data)
    assert check['valid'] == (severity == 'advisory')
    [finding] = check['findings']
    assert finding['code'] == 'SUPERVISION_LEVEL'
    assert finding['severity'] == ('error' if severity == 'mandatory' else 'warning')
    assert ('mandatory' in finding['message']) == (severity == 'mandatory')
    assert finding['shift_id'] == min(data['focus_ids'])
    assert finding['rule_id'] == data['policies'][0]['id']
    assert finding['detail'] == {
        'within': within, 'affected_shift_ids': sorted(data['focus_ids']),
        'trainees': 2, 'supervisors': 2, 'assigned': 2, 'missing': 0,
        'actual': {first: 2, second: 0}, 'eligible_supervisors': sorted([first, second]),
        'maximum': 2, 'minimum': 0, 'maximum_gap': 1, 'reason': 'imbalance',
        'ineligible_trainee_ids': [], 'expected': {first: 1, second: 1},
        'expected_maximum': 1, 'expected_minimum': 1, 'rule_severity': severity, 'rule_strength': 'medium',
    }
    data['shifts'][1]['participants'][-1]['supervisor_person_id'] = second
    assert evaluate(data)['findings'] == []


def test_absent_supervisors_leave_each_occurrence_unpaired():
    data = _rounds()
    for shift in data['shifts']:
        place(data, shift['id'], [shift['participants'][-1]['person_id']])
    check = evaluate(data)
    [finding] = [f for f in check['findings'] if f['code'] == 'SUPERVISION_LEVEL']
    detail = finding['detail']
    assert finding['severity'] == 'error'
    assert detail['reason'] == 'unpaired'
    assert detail['assigned'] == 0 and detail['missing'] == 2
    assert detail['eligible_supervisors'] == [] and detail['actual'] == detail['expected'] == {}


@pytest.mark.parametrize('within', ['session', 'calendar_week', 'week', 'rota'])
def test_session_and_period_spreads_keep_their_own_windows(within):
    data = _rounds(within, days=4)
    first, second, *_ = data['people']
    # Thursday to Saturday are in one department week, Sunday starts the next.
    data['shifts'][2]['participants'][-1]['supervisor_person_id'] = second
    check = evaluate(data)
    if within == 'rota':
        [finding] = check['findings']
        assert finding['code'] == 'SUPERVISION_LEVEL'
        assert finding['detail']['actual'] == {first: 3, second: 1}
    else:
        assert check['findings'] == []


def test_period_compares_attending_supervisors_even_when_eligibility_changes():
    data = _rounds()
    first, second, *_ = data['people']
    data['grants'][1]['starts_on'] = '2026-10-02'
    data['shifts'][0]['participants'].pop(1)
    [finding] = evaluate(data)['findings']
    assert finding['detail']['actual'] == {first: 2, second: 0}
    assert finding['detail']['expected'] == {first: 1, second: 1}
    assert finding['detail']['reason'] == 'imbalance'
    data['shifts'][1]['participants'][-1]['supervisor_person_id'] = second
    assert evaluate(data)['findings'] == []


def test_unavoidable_gap_uses_only_attended_sessions_for_expected_loads():
    data = _rounds(days=4)
    first, second, *_ = data['people']
    for shift in data['shifts'][1:]:
        shift['participants'].pop(1)
    [finding] = evaluate(data)['findings']
    assert finding['detail']['reason'] == 'infeasible_imbalance'
    assert finding['detail']['actual'] == {first: 4, second: 0}
    assert finding['detail']['expected'] == {first: 3, second: 1}


def test_period_tie_break_and_affected_sessions_are_independent_of_input_order():
    data = _rounds(days=3, tie_breaker='display_name')
    first, second, *_ = data['people']
    data['people'][first]['display_name'] = 'Z'
    data['people'][second]['display_name'] = 'A'
    [finding] = evaluate(data)['findings']
    assert finding['detail']['eligible_supervisors'] == [second, first]
    assert finding['detail']['expected'] == {first: 1, second: 2}
    data['shifts'].reverse()
    for shift in data['shifts']:
        shift['participants'].reverse()
    assert evaluate(data)['findings'] == [finding]


def test_levelled_spread_still_compares_only_matching_capacity_profiles():
    data = _rounds('week', mode='levelled')
    first, second, *_ = data['people']
    [finding] = evaluate(data)['findings']
    assert finding['detail']['actual'] == {first: 2, second: 0}
    data['policies'].append(_policy(data, {'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 1},
                                     person_id=first))
    assert evaluate(data)['findings'] == []


@pytest.mark.parametrize('within', ['session', 'calendar_week'])
def test_a_balanced_period_does_not_hide_session_imbalance(within):
    data = _rounds(within)
    first, second, trainee, other = data['people']
    for shift, supervisor in zip(data['shifts'], (first, second), strict=True):
        place(data, shift['id'], [first, second, {'person_id': trainee, 'supervisor_person_id': supervisor},
                                  {'person_id': other, 'supervisor_person_id': supervisor}])
    check = evaluate(data)
    assert not check['valid']
    assert {f['shift_id']: f['detail']['actual'] for f in check['findings']
            if f['code'] == 'SUPERVISION_LEVEL' and f['severity'] == 'error'} == {
        data['focus_ids'][0]: {first: 2, second: 0}, data['focus_ids'][1]: {first: 0, second: 2},
    }
    assert len(check['findings']) == 2


def test_rank_restriction_excludes_an_ineligible_supervisor_and_stays_hard():
    data = _rounds(severity='advisory')
    first, second, *_ = data['people']
    supervisor_rank = data['memberships'][0]['category_id']
    data['policies'].append(_policy(data, {'kind': 'supervision_limit', 'mode': 'allowed_ranks',
                                           'trainee_category_ids': [supervisor_rank]}, person_id=second))
    assert evaluate(data)['findings'] == []
    data['shifts'][1]['participants'][-1]['supervisor_person_id'] = second
    check = evaluate(data)
    assert not check['valid']
    [rank] = [f for f in check['findings'] if f['code'] == 'SUPERVISION_RANK']
    assert rank['severity'] == 'error' and rank['shift_id'] == data['focus_ids'][1]
    [spread] = [f for f in check['findings'] if f['code'] == 'SUPERVISION_LEVEL']
    assert spread['severity'] == 'warning' and spread['detail']['reason'] == 'unpaired'
    assert spread['detail']['actual'] == {first: 1} and spread['detail']['missing'] == 1


@pytest.mark.parametrize('overflow', [False, True])
def test_capacity_and_permitted_overflow_apply_to_each_session(overflow):
    data = _rounds(days=4)
    first, second, trainee, other = data['people']
    rank = data['memberships'][-1]['category_id']
    limit = {'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 1, 'trainee_category_ids': [rank]}
    if overflow:
        limit.update(overflow_maximum=1, overflow_category_ids=[rank])
    data['policies'].append(_policy(data, limit))
    [spread] = evaluate(data)['findings']
    assert spread['detail']['reason'] == 'imbalance'
    assert spread['detail']['expected'] == {first: 2, second: 2}
    for shift in data['shifts'][2:]:
        shift['participants'][-1]['supervisor_person_id'] = second
    assert evaluate(data)['findings'] == []
    # The period still balances 3:2. Only the first session uses a second place.
    place(data, data['focus_ids'][0], [first, second, {'person_id': trainee, 'supervisor_person_id': first},
                                       {'person_id': other, 'supervisor_person_id': first}])
    check = evaluate(data)
    [finding] = check['findings']
    assert check['valid'] is overflow
    assert finding['shift_id'] == data['focus_ids'][0] and finding['person_id'] == first
    assert finding['code'] == ('CAPACITY_OVERFLOW' if overflow else 'SUPERVISOR_SCOPED_CAPACITY')
    assert finding['severity'] == ('warning' if overflow else 'error')
    assert finding['detail']['scheduled'] == 2 and finding['detail']['maximum'] == 1
    if overflow:
        assert finding['detail']['permitted_maximum'] == 2
