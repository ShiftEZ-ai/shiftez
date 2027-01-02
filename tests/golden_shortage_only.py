"""Golden witness for mandatory cover taking precedence over desired staffing."""
from collections import Counter
from copy import deepcopy

from tests.golden_checks import feasible, register_check, solve
from tests.golden_safety import policy


@register_check
def check_shortage_only(data, ids, spec):
    expected = spec['expect']
    control = deepcopy(data)
    [line] = policy(control, ids['workload'])['definition']['rule']['lines']
    enabled = line['settings']['block_quota'].pop('shortage_only')
    assert enabled is True

    def assignments(snapshot, result, case):
        shifts = feasible(snapshot, result)['shifts']
        loads = Counter(p['person_id'] for shift in shifts for p in shift['participants'])
        assert loads.keys() == {ids['p0'], ids['p1']}
        assert sorted(loads.values()) == case['loads']
        assert sorted(len(shift['participants']) for shift in shifts) == case['staffing']
        return loads.total()

    bindings = 0
    for seed in expected['seed_robustness']['seeds']:
        result = solve(data, seed)
        minimum = expected['minimum_extras']
        reserved = assignments(data, result, minimum)
        assert result['shortage_proof']['minimum'] == minimum['minimum']
        ordinary = solve(control, seed)
        assert 'shortage_proof' not in ordinary
        filled = assignments(control, ordinary, expected['counterfactual'])
        bindings += filled - reserved
    return {'assertions': {'minimum_extras', 'counterfactual', 'seed_robustness'},
            'bindings': {'workload': bindings}}
