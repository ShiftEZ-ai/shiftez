"""Separate occurrence credits on overlapping date sets."""
from copy import deepcopy

from packages.domain.validation import evaluate
from tests.golden_checks import feasible, place, register_check, shift, solve


@register_check
def check_independent_minima(data, ids, spec):
    expected = spec['expect']
    counts = expected['validator']
    control = expected['counterfactual']
    monday, person, rule = ids['monday'], ids['p0'], ids['workload']

    def credits(draft):
        report = evaluate(draft)['quota_report']
        assert report['complete'], report
        rows = [r for r in report['rows'] if r['policy_id'] == rule and r['person_id'] == person]
        assert {r['occurrence']['set_id'] for r in rows} == {ids['short'], ids['long']}
        return sorted(r['actual'] for r in rows)

    short = deepcopy(data)
    short['shifts'] = [shift(short, monday)]
    short['focus_ids'] = [monday]
    shared = deepcopy(short)
    policy, = [p for p in shared['policies'] if p['id'] == rule]
    # Only the longer line changes. It may now count Monday alongside the one-day minimum.
    longer, = [line['settings']['block_quota'] for line in policy['definition']['rule']['lines']
               if line['settings']['block_quota']['date_set_id'] == ids['long']]
    del longer['independent_minimum']
    for draft, key in ((short, 'short'), (shared, 'shared')):
        worked = deepcopy(draft)
        place(worked, monday, [person])
        assert credits(worked) == counts[key]

    binding = 0
    for seed in expected['seed_robustness']['seeds']:
        full = feasible(data, solve(data, seed, feasibility_only=True))
        assert credits(full) == counts['distinct']
        limited = solve(short, seed, feasibility_only=True)
        allowed = solve(shared, seed, feasibility_only=True)
        assert (limited['status'], limited['solver_status']) == (control['independent'], 'INFEASIBLE')
        assert allowed['status'] == control['shared']
        assert credits(feasible(shared, allowed)) == counts['shared']
        binding += int(limited['status'] != allowed['status'])
    return {'assertions': {'validator', 'counterfactual', 'seed_robustness'}, 'bindings': {'workload': binding}}
