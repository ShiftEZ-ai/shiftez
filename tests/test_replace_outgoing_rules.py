"""Outgoing removal must match a complete validation before and after each pick."""
from copy import deepcopy

import pytest

from apps.api.services import staffing
from apps.api.services.issues import best_replacements
from tests.rota_strategies import RANK, policy, snapshot, uid
from tests.test_replace_ranking import reference_replacements


def rota():
    # The first night spans the London spring clock change. Sunday's day duty
    # consumes its rest if the second night is removed and ends the run early.
    data = snapshot({'zone': 'Europe/London', 'first': '2027-03-27', 'people': 4,
                     'duties': [[0, 'night'], [1, 'day'], [1, 'night'], [3, 'day']],
                     'placed': [[i, 0] for i in range(4)], 'cover': {'night': [1, 1], 'day': [1, 1]},
                     'rules': [], 'leave': []})
    data['availability'].append({'id': uid('away'), 'kind': 'recorded_leave', 'person_id': uid('p0'),
                                 'start': data['shifts'][0]['start'], 'end': data['shifts'][-1]['end']})
    other = {'person_id': uid('p3')}
    data['policies'] = [
        policy('rest', {'kind': 'rest_after_duty_run', 'assignment_type_ids': [uid('night')],
                        'run_days': 1, 'hours': 12}, other),
        policy('cap', {'kind': 'max_consecutive_duty_days', 'assignment_type_ids': [uid('night')],
                       'maximum': 1}, {'person_ids': [uid('p3')]}),
        policy('days', {'kind': 'max_consecutive_days', 'maximum': 1}, other),
        policy('weekends', {'kind': 'max_consecutive_weekends', 'maximum': 1}, other),
        policy('weekly', {'kind': 'max_duties', 'maximum': 6, 'window': 'week'}),
    ]
    return data


def preview(data, monkeypatch, duties):
    targets = {(uid(f'd{i}'), uid('p0')): [f'leave-{i}'] for i in duties}
    candidates = {uid('p1'), uid('p2')}
    expected = reference_replacements(deepcopy(data), targets, candidates)
    original = deepcopy(data)
    evaluate = staffing.evaluate
    passes = []

    def measure(view, **kwargs):
        if view.get('_partial') == {'shifts': set(), 'people': {uid('p0')}}:
            passes.append(len(view['shifts']))
        return evaluate(view, **kwargs)

    monkeypatch.setattr(staffing, 'evaluate', measure)
    rows = best_replacements(data, targets, candidates)
    assert rows == expected
    assert data == original
    return rows, passes


@pytest.mark.parametrize('leave', [True, False])
def test_other_peoples_runs_need_no_outgoing_rechecks(monkeypatch, leave):
    data = rota()
    if not leave:
        data['availability'].clear()
    data['policies'][0]['definition']['scope'] = {'conditions': {'match': 'all', 'conditions': [
        {'match': 'any', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [uid('p3')]}]}]}}
    data['policies'].extend([
        policy('daily', {'kind': 'max_duties', 'maximum': 0, 'window': 'day'}, severity='advisory'),
        policy('hours', {'kind': 'max_hours', 'hours': 1, 'window': 'day'}, severity='advisory'),
    ])
    rows, passes = preview(data, monkeypatch, [2, 0])
    assert [row['shift_id'] for row in rows] == [uid('d0'), uid('d2')]
    assert {row['replacement_id'] for row in rows} == {uid('p1'), uid('p2')}
    assert [[f['code'] for f in row['findings']] for row in rows] == [
        ['MAX_DUTIES', 'MAX_HOURS', 'MAX_HOURS']] * 2
    assert passes == []


@pytest.mark.parametrize('run_rule', [True, False])
@pytest.mark.parametrize(('limit', 'partial'), [
    ({'kind': 'max_hours', 'hours': 24}, False),
    ({'kind': 'max_duties', 'maximum': 0}, False),
    ({'kind': 'max_duties', 'maximum': 0}, True),
])
@pytest.mark.parametrize('covers_week_end', [True, False])
def test_weekly_cap_moves_to_the_last_duty(monkeypatch, run_rule, limit, partial, covers_week_end):
    data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 4,
                     'duties': [[1, 'day'], [5, 'night']], 'placed': [[0, 0], [1, 0]],
                     'cover': {'day': [1, 1], 'night': [1, 1]}, 'rules': [], 'leave': []})
    data['workspace']['ends_on'] = '2027-06-20'
    night = data['shifts'][1]
    data['types'][uid('night')]['definition']['maximum_duration_minutes'] = 36 * 60
    night['type_snapshot']['definition']['maximum_duration_minutes'] = 36 * 60
    night['start'] = night['participants'][0]['start'] = '2027-06-19T18:00:00+00:00'
    night['end'] = night['participants'][0]['end'] = (
        '2027-06-21T00:00:00+00:00' if covers_week_end else '2027-06-20T23:00:00+00:00')
    if partial:
        night['participants'][0]['end'] = '2027-06-19T23:00:00+00:00'
    scope = {'person_id': uid('p0')} if limit['kind'] == 'max_duties' else {}
    data['policies'] = [policy('weekly', {**limit, 'window': 'week'}, scope)]
    if run_rule:
        data['policies'].append(policy('rest', {'kind': 'rest_after_duty_run', 'assignment_type_ids': [uid('night')],
                                                'run_days': 1, 'hours': 12}, {'person_id': uid('p3')}))
    # Removing Tuesday lowers the count but moves the violation to Saturday's
    # shift. Only a shift covering the whole window end changes outside_rota.
    rows, passes = preview(data, monkeypatch, [0])
    if covers_week_end:
        assert rows[0]['replacement_id'] is None
        assert rows[0]['why'] == 'No one free who no rule stops'
        assert passes == [2, 2]
    else:
        assert rows[0]['replacement_id'] in {uid('p1'), uid('p2')}
        assert rows[0]['findings'] == []


@pytest.mark.parametrize('scope', [
    {}, {'person_ids': [uid('p0'), uid('p3')]}, {'category_id': RANK},
    {'conditions': {'match': 'any', 'conditions': [
        {'field': 'person_ids', 'op': 'any', 'values': [uid('p3')]},
        {'field': 'category_ids', 'op': 'any', 'values': [RANK]}]}},
])
def test_removing_a_continuation_can_expose_mandatory_rest_even_on_leave(scope, monkeypatch):
    data = rota()
    data['policies'][0] = policy('rest', data['policies'][0]['definition']['rule'], scope)
    rows, passes = preview(data, monkeypatch, [2])
    assert rows[0]['replacement_id'] is None
    assert rows[0]['why'] == 'No one free who no rule stops'
    assert passes == [4, 4]


@pytest.mark.parametrize('case', [
    'rolling', 'overlap', 'override', 'external', 'days', 'weekends', 'supervisor', 'reason', 'exception',
    'older', 'lead', 'group',
])
def test_uncertain_removals_still_compare_both_sides(case, monkeypatch):
    data = rota()
    if case == 'rolling':
        data['policies'].append(policy('rolling', {'kind': 'max_hours', 'hours': 40, 'window': 'rolling'}))
    elif case == 'overlap':
        day = data['shifts'][1]
        day['end'] = day['participants'][0]['end'] = '2027-03-28T20:00:00+00:00'
    elif case == 'reason':
        data['shifts'][0]['participants'][0]['override_reason'] = 'Prior approval'
    elif case == 'older':
        data['_older_rules'] = [(uid('weekly'), 1, [])]
    elif case == 'lead':
        data['policies'].append(policy('lead', {'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': 1},
                                       {'assignment_type_id': uid('night')}))
        data['shifts'][2]['participants'][0]['team_lead'] = True
    elif case == 'group':
        data['policies'][-1]['definition']['scope']['conditions'] = {'match': 'any', 'conditions': [
            {'field': 'person_ids', 'op': 'any', 'values': [uid('p3')]},
            {'field': 'category_ids', 'op': 'any', 'values': [RANK]}]}
    elif case == 'exception':
        data['policies'][-1]['definition']['exception_allowed'] = True
        data['exceptions'].append({'id': uid('exception'), 'person_id': uid('p0'), 'policy_id': uid('weekly'),
                                   'policy_revision': 1, 'status': 'approved', 'starts_on': '2027-03-01',
                                   'ends_on': '2027-04-01'})
    elif case == 'override':
        data['policies'].append(policy('replacement', {'kind': 'max_duties', 'maximum': 5},
                                       overrides=[uid('weekly')]))
    elif case == 'external':
        data['availability'].append({**data['availability'][0], 'id': uid('outside'), 'kind': 'external_commitment'})
    elif case in {'days', 'weekends'}:
        rule = next(p for p in data['policies'] if p['name'] == case)
        rule['definition']['scope']['person_id'] = uid('p0')
    elif case == 'supervisor':
        data['policies'].append(policy('supervisor', {'kind': 'max_duties', 'maximum': 5, 'group_by': 'supervisor'}))
    rows, passes = preview(data, monkeypatch, [2])
    if case == 'lead':
        assert rows[0]['team_lead'] is True
    assert passes == [4, 4]
