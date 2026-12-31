"""Shape rules (runs, days off, weekend shape, succession, together/apart): the validator reports each breach as a
warning, the solver avoids them, and the score counts them under preferences (packages/domain/patterns.py)."""
import copy

import pytest

from packages.domain.cp_sat import generate
from packages.domain.score import schedule_score
from packages.domain.validation import evaluate

DAY = '2026-10-{:02}T{}:00+02:00'  # 4 October 2026 is a Sunday; Friday 9 and Saturday 10 are a weekend (Fri-Sat)


def duty(h, name):
    return h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01',
                                            'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']


def rota(h, plan, start='2026-10-04', end='2026-10-12'):
    """plan: [(day, type, [people], (from, to))] -> the draft's validation."""
    w = h.workspace(start=start, end=end)
    result = None
    for day, typ, people, (a, b) in plan:
        result = h.shift(w, typ=typ, start=DAY.format(day, a), end=DAY.format(day, b), people=people)
        w = result['workspace']
    return w, result['validation']


def codes(validation, rule_id):
    return sorted({f['code'] for f in validation['findings'] if f['rule_id'] == rule_id})


AM, PM = ('08:00', '12:00'), ('14:00', '18:00')


@pytest.mark.parametrize('rule,days,expected', [
    ({'kind': 'run_length', 'minimum': 2}, [4], ['RUN_TOO_SHORT']),
    ({'kind': 'run_length', 'minimum': 2}, [4, 5], []),
    ({'kind': 'run_length', 'maximum': 2}, [4, 5, 6], ['RUN_TOO_LONG']),
    ({'kind': 'days_off_run', 'minimum': 2}, [4, 6], ['DAYS_OFF_SHORT']),
    ({'kind': 'days_off_run', 'minimum': 2}, [4, 7], []),
    ({'kind': 'weekend_shape', 'shape': 'complete', 'weekend_start': 4, 'weekend_days': 2}, [9], ['WEEKEND_SPLIT']),
    ({'kind': 'weekend_shape', 'shape': 'complete', 'weekend_start': 4, 'weekend_days': 2}, [9, 10], []),
    ({'kind': 'weekend_shape', 'shape': 'complete', 'weekend_start': 4, 'weekend_days': 2}, [8, 11], []),
])
def test_day_patterns_are_reported_as_advisory_warnings(h, rule, days, expected):
    policy = h.policy(rule, severity='advisory')
    person = h.seed['people'][0]
    _, validation = rota(h, [(d, None, [person], AM) for d in days])
    assert codes(validation, policy['id']) == expected
    assert validation['valid']  # advisory: never blocking
    assert all(f['severity'] == 'warning' and f['person_id'] == person for f in validation['findings'] if f['rule_id'] == policy['id'])


def test_types_and_people_patterns(h):
    early, late = duty(h, 'Early'), duty(h, 'Late')
    a, b = h.seed['people'][:2]
    cases = [
        ({'kind': 'weekend_shape', 'shape': 'identical_types'}, [(9, early, [a], AM), (10, late, [a], PM)], 'WEEKEND_TYPES_DIFFER'),
        ({'kind': 'shift_succession', 'mode': 'forward', 'type_order': [early, late]}, [(4, late, [a], PM), (5, early, [a], AM)], 'SHIFT_ORDER'),
        ({'kind': 'shift_succession', 'mode': 'avoid', 'from_type_ids': [late], 'to_type_ids': [early], 'within_days': 2},
         [(4, late, [a], PM), (6, early, [a], AM)], 'SHIFT_SUCCESSION'),
        ({'kind': 'shift_succession', 'mode': 'rest_after_series', 'from_type_ids': [late], 'series_length': 2, 'rest_days': 2},
         [(4, late, [a], PM), (5, late, [a], PM), (7, early, [a], AM)], 'REST_AFTER_SERIES'),
        ({'kind': 'together_apart', 'mode': 'apart', 'person_ids': [a, b]}, [(4, early, [a], AM), (4, late, [b], PM)], 'WORK_APART'),
        ({'kind': 'together_apart', 'mode': 'together', 'person_ids': [a, b]}, [(4, early, [a], AM)], 'WORK_TOGETHER'),
    ]
    for rule, plan, code in cases:
        policy = h.policy(rule, severity='advisory')
        w, validation = rota(h, plan)
        assert codes(validation, policy['id']) == [code], (rule, validation['findings'])
        # The same breach costs preference points, not rule points, and says why.
        score = schedule_score(h.snapshot(w), validation)
        assert score['components']['preferences']['lost'] > 0 and score['components']['rules']['value'] in (None, 1.0)
        assert any(policy['name'] in line['text'] for line in score['why'])
        h.command('coordinator', 'workspace.archive', {'reason': 'Next case'}, w['id'], w['revision'])
        h.command('approver', 'policy.retire', {'reason': 'Next case'}, policy['id'], policy['revision'])
    # A compliant pattern is quiet.
    policy = h.policy({'kind': 'shift_succession', 'mode': 'forward', 'type_order': [early, late]}, severity='advisory')
    _, validation = rota(h, [(4, early, [a], AM), (5, late, [a], PM)])
    assert codes(validation, policy['id']) == []


def test_shape_rules_are_advisory_only(h):
    response = h.command('coordinator', 'policy.create', {'name': 'Runs', 'owner': 'Owner', 'source': 'Department decision', 'starts_on': '2020-01-01',
        'definition': {'rule': {'kind': 'run_length', 'minimum': 2}, 'scope': {}, 'severity': 'mandatory'}}, status=422)
    assert 'advisory' in str(response)


# Solver: tiny rotas where the configured score weights make avoiding the pattern worthwhile.
def solve(h, plan, people=2, wishes=()):
    w, _ = rota(h, plan)
    data = h.snapshot(w)
    data['people'] = {pid: data['people'][pid] for pid in h.seed['people'][:people]}
    data['wishes'] = list(wishes)
    result = generate(data, 20)
    assert result['status'] == 'candidate_feasible', result.get('status')
    worked = {}
    for addition in result['additions']:
        shift = next(s for s in data['shifts'] if s['id'] == addition['shift_id'])
        worked.setdefault(addition['participant']['person_id'], []).append((int(shift['start'][8:10]), shift['assignment_type_id']))
    return worked, result


def advisory(h, rule):
    return h.policy(rule, severity='advisory')


def empty_plan(days, typ=None, slot=AM):
    return [(d, typ, [], slot) for d in days]


@pytest.mark.parametrize('rule,days', [
    ({'kind': 'run_length', 'minimum': 2}, [4, 5, 6, 7]),
    ({'kind': 'days_off_run', 'minimum': 2}, [4, 5, 6, 7, 8, 9]),
    ({'kind': 'weekend_shape', 'shape': 'complete'}, [9, 10]),
])
def test_solver_follows_day_patterns(h, rule, days):
    advisory(h, rule)
    worked, result = solve(h, empty_plan(days))
    # These candidates can satisfy the shape while retaining a good workload score.
    assert not [f for f in result['validation']['findings'] if (f.get('detail') or {}).get('kind') == rule['kind']], worked


def test_solver_follows_type_and_people_patterns(h):
    early, late = duty(h, 'Early'), duty(h, 'Late')
    a, b = h.seed['people'][:2]
    # Same duty all weekend.
    policy = advisory(h, {'kind': 'weekend_shape', 'shape': 'identical_types'})
    worked, _ = solve(h, empty_plan([9, 10], early) + empty_plan([9, 10], late))
    assert all(len({t for _, t in mine}) == 1 for mine in worked.values()), worked
    h.command('approver', 'policy.retire', {'reason': 'Next case'}, policy['id'], policy['revision'])
    # Forward rotation: never late then early.
    policy = advisory(h, {'kind': 'shift_succession', 'mode': 'forward', 'type_order': [early, late]})
    worked, result = solve(h, empty_plan([4, 5], early, AM) + empty_plan([4, 5], late, PM))
    assert not [f for f in result['validation']['findings'] if f['code'] == 'SHIFT_ORDER'], worked
    h.command('approver', 'policy.retire', {'reason': 'Next case'}, policy['id'], policy['revision'])
    # Together and apart: two days, two places a day, three candidates.
    for mode in ('together', 'apart'):
        policy = advisory(h, {'kind': 'together_apart', 'mode': mode, 'person_ids': [a, b]})
        worked, result = solve(h, empty_plan([4, 5], early, AM) + empty_plan([4, 5], late, PM), people=3)
        first, second = ({d for d, _ in worked.get(pid, [])} for pid in (a, b))
        # A named person need not work: together means equal worked days, apart means disjoint days.
        assert (first == second if mode == 'together' else first.isdisjoint(second)), (mode, worked)
        assert not codes(result['validation'], policy['id'])
        h.command('approver', 'policy.retire', {'reason': 'Next case'}, policy['id'], policy['revision'])


def test_solver_rests_after_a_series(h):
    late = duty(h, 'Late series')
    advisory(h, {'kind': 'shift_succession', 'mode': 'rest_after_series', 'from_type_ids': [late], 'series_length': 1, 'rest_days': 1})
    early = duty(h, 'Early after')
    worked, result = solve(h, empty_plan([4], late, PM) + empty_plan([5], early, AM))
    assert not [f for f in result['validation']['findings'] if f['code'] == 'REST_AFTER_SERIES'], worked
    assert len(worked) == 2  # the late person does not take the next morning


def test_overnight_day_counting_is_unified_across_validation_patterns_and_solver():
    """Issue #4538: overnight duties count on their local start day in both max_consecutive_days and run_length."""
    from packages.domain.quota_capacity import DutyCapacity
    from packages.domain.time import local_midnight
    from tests.rota_strategies import participant, policy as make_policy, snapshot

    def nights_snapshot(spans, *, assigned=True):
        data = snapshot({'zone': 'Africa/Cairo', 'first': '2026-10-04', 'people': 1,
                         'duties': [[i, 'day'] for i in range(len(spans))],
                         'rules': [], 'leave': [], 'cover': {'day': [1, 1]}, 'placed': []})
        data['workspace']['ends_on'] = '2026-10-10'
        person = next(iter(data['people']))
        for shift, (start, end) in zip(data['shifts'], spans, strict=True):
            shift.update(start=start, end=end,
                         participants=[participant(shift['id'], person, start, end)] if assigned else [])
        cap = make_policy('Max consecutive days', {'kind': 'max_consecutive_days', 'maximum': 2}, {'person_id': person})
        shape = make_policy('Run length', {'kind': 'run_length', 'maximum': 2}, {'person_id': person}, severity='advisory')
        daily_hours = make_policy('Daily hours', {'kind': 'max_hours', 'hours': 12, 'window': 'day'}, {'person_id': person})
        data['policies'] = [cap, shape, daily_hours]
        return data, person, cap, shape, daily_hours

    two_nights = [
        ('2026-10-04T20:00:00+03:00', '2026-10-05T08:00:00+03:00'),
        ('2026-10-05T20:00:00+03:00', '2026-10-06T08:00:00+03:00'),
    ]
    three_nights = [*two_nights, ('2026-10-06T20:00:00+03:00', '2026-10-07T08:00:00+03:00')]

    # Two consecutive nights are 2 days, not 3: neither max_consecutive_days nor run_length fires.
    data, person, cap, shape, daily_hours = nights_snapshot(two_nights)
    checked = evaluate(data)
    assert codes(checked, cap['id']) == []
    assert codes(checked, shape['id']) == []

    # Daily max_hours budget in DutyCapacity still deducts post-midnight hours of the previous night.
    zone = data['organisation']['timezone']
    capacity = DutyCapacity(data)
    hours_policy = next(p for p in capacity.policies if p['id'] == daily_hours['id'])
    # On Oct 6 (00:00..24:00), the Oct 5 20:00->Oct 6 08:00 night already spends 8h of the 12h daily ceiling.
    remaining_us = capacity._budget(hours_policy, person, local_midnight('2026-10-06', zone), local_midnight('2026-10-07', zone))
    assert abs(remaining_us / 3_600_000_000 - 4.0) < 1e-6

    # Adding a third consecutive night triggers BOTH max_consecutive_days (3) and run_length (3).
    data3, _, cap3, shape3, _ = nights_snapshot(three_nights)
    checked3 = evaluate(data3)
    assert codes(checked3, cap3['id']) == ['CONSECUTIVE_DAYS']
    assert codes(checked3, shape3['id']) == ['RUN_TOO_LONG']
    cap_finding = next(f for f in checked3['findings'] if f['rule_id'] == cap3['id'])
    assert cap_finding['detail']['days'] == 3

    # CP-SAT agrees: two open nights fit under max_consecutive_days=2, while three do not.
    data2_open, _, cap2_open, _, _ = nights_snapshot(two_nights, assigned=False)
    data2_open['policies'] = [cap2_open]
    solved2 = generate(data2_open, 5, workers=1, deterministic=True, feasibility_only=True)
    assert solved2['solver_status'] in {'OPTIMAL', 'FEASIBLE'} and solved2['status'] == 'candidate_feasible', solved2
    assert len(solved2['additions']) == 2, solved2

    data3_open, _, cap3_open, _, _ = nights_snapshot(three_nights, assigned=False)
    data3_open['policies'] = [cap3_open]
    solved3 = generate(data3_open, 5, workers=1, deterministic=True, feasibility_only=True)
    assert solved3['solver_status'] == 'INFEASIBLE', solved3
