"""Golden witness for DutyAlternation: whole-day alternation, start date, tolerance, priority tiers, and lead mode."""
import copy

from packages.domain.generation import generate as greedy
from packages.domain.validation import evaluate, finding_observations
from tests.golden_checks import feasible, place, register_check, shift, solve


@register_check
def check_duty_alternation(data, ids, spec):
    expected = spec['expect']
    p0, p1 = ids['p0'], ids['p1']
    first, second = sorted([p0, p1])
    days = [('d1_am', 'd1_pm'), ('d2_am', 'd2_pm'), ('d3_am', 'd3_pm')]

    def who(draft, key):
        return [p['person_id'] for p in shift(draft, ids[key])['participants']]

    # 1. Whole-day alternation across seeds and greedy.
    for seed in expected['seed_robustness']['seeds']:
        cand = feasible(data, solve(data, seed))
        for am, pm in days:
            assert who(cand, am) == who(cand, pm)
        assert [who(cand, am)[0] for am, _ in days] == [first, second, first]
        assert not [f for f in finding_observations(evaluate(cand)) if f['code'].startswith('DUTY_ALTERNATION_')]
    cand_g = feasible(data, greedy(data, 5, deterministic=True))
    for am, pm in days:
        assert who(cand_g, am) == who(cand_g, pm)
    assert [who(cand_g, am)[0] for am, _ in days] == [first, second, first]

    # 2. Sequence start date: shifting sequence_starts_on to 2027-01-05 ignores 2027-01-04.
    late_start = copy.deepcopy(data)
    alt = next(p for p in late_start['policies'] if p['id'] == ids['alt'])
    alt['definition']['rule']['lines'][0]['settings']['duty_alternation']['sequence_starts_on'] = '2027-01-05'
    for key in ('d1_am', 'd1_pm'):
        place(late_start, ids[key], [{'person_id': first, 'fixed': True}])
    cand_ls = feasible(late_start, solve(late_start, expected['seed_robustness']['seeds'][0]))
    assert who(cand_ls, 'd2_am') == who(cand_ls, 'd2_pm') == [first]
    assert who(cand_ls, 'd3_am') == who(cand_ls, 'd3_pm') == [second]

    # 3. Fair rotation tolerance (tolerance_units and tolerance_percent).
    tol = copy.deepcopy(data)
    alt_tol = next(p for p in tol['policies'] if p['id'] == ids['alt'])
    alt_tol['definition']['rule']['lines'][0]['settings']['duty_alternation'].update(
        tolerance_units=1, tolerance_percent=25)
    for key in ('d1_am', 'd1_pm', 'd2_am', 'd2_pm'):
        place(tol, ids[key], [first])
    for key in ('d3_am', 'd3_pm'):
        place(tol, ids[key], [second])
    assert not [f for f in finding_observations(evaluate(tol)) if f['code'] == 'DUTY_ALTERNATION_ORDER']
    for key in ('d3_am', 'd3_pm'):
        place(tol, ids[key], [first])
    warns = [f for f in finding_observations(evaluate(tol)) if f['code'] == 'DUTY_ALTERNATION_ORDER']
    assert len(warns) == 1

    # 4. Priority groups (senior rank beats junior rank).
    prio = copy.deepcopy(data)
    alt_p = next(p for p in prio['policies'] if p['id'] == ids['alt'])
    alt_p['definition']['rule']['lines'][0]['settings']['duty_alternation']['priority_groups'] = [
        {'conditions': [{'field': 'category_ids', 'values': [ids['rank_sen']]}]},
        {'conditions': [{'field': 'category_ids', 'values': [ids['rank_jun']]}]},
    ]
    cand_p = feasible(prio, solve(prio, expected['seed_robustness']['seeds'][0]))
    assert who(cand_p, 'd1_am') == who(cand_p, 'd1_pm') == [p0]

    # 5. Lead-only mode.
    lead_only = copy.deepcopy(data)
    for key in ('d1_am', 'd1_pm', 'd2_am', 'd2_pm', 'd3_am', 'd3_pm'):
        s = shift(lead_only, ids[key])
        s['type_snapshot']['definition']['requirements'][0].update(minimum=2, maximum=2)
        place(lead_only, ids[key], [p0, p1])
    lead_only['types'][ids['type']]['definition']['requirements'][0].update(minimum=2, maximum=2)
    lead_only['policies'].append({
        'id': '00000000-0000-4000-8000-000000009599', 'name': 'Golden Alt Lead', 'status': 'active', 'active': True,
        'department_id': lead_only['workspace']['department_id'], 'revision': 1, 'kind': 'team_lead_requirement',
        'definition': {'scope': {'assignment_type_id': ids['type']}, 'severity': 'mandatory', 'strength': 'medium',
                       'rule': {'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': 1, 'continuity': 'whole_duty'}},
    })
    alt_l = next(p for p in lead_only['policies'] if p['id'] == ids['alt'])
    alt_l['definition']['rule']['lines'][0]['settings']['duty_alternation']['lead_only'] = True
    cand_l = feasible(lead_only, solve(lead_only, expected['seed_robustness']['seeds'][0]))
    leads_d1_am = [p['person_id'] for p in shift(cand_l, ids['d1_am'])['participants'] if p.get('team_lead')]
    leads_d1_pm = [p['person_id'] for p in shift(cand_l, ids['d1_pm'])['participants'] if p.get('team_lead')]
    leads_d2_am = [p['person_id'] for p in shift(cand_l, ids['d2_am'])['participants'] if p.get('team_lead')]
    assert leads_d1_am == leads_d1_pm and leads_d1_am != leads_d2_am

    return {'assertions': {'whole_day', 'sequence_start', 'tolerance', 'priority_tiers', 'lead_mode', 'seed_robustness'},
            'bindings': {'alt': len(warns)}}
