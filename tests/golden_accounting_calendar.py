"""Golden witness for block quotas aligned to a named accounting calendar."""
import copy

from packages.domain.validation import evaluate, finding_observations
from tests.golden_checks import disabled, feasible, place, register_check, shift, solve


@register_check
def check_accounting_calendar(data, ids, spec):
    expected = spec['expect']
    person = ids[expected['validator']['scope_person']]
    other = ids[expected['counterfactual']['assigned_to']]
    same_window = ids[expected['counterfactual']['open']]
    rule = ids['quota']

    def observe(work, name):
        checked = evaluate(work)
        counts = sorted([r['starts_on'], r['ends_on'], r['actual']] for r in checked['quota_report']['rows']
                        if r['policy_id'] == rule and r['person_id'] == person)
        assert counts == expected['validator'][name], checked
        codes = {r['code'] for r in finding_observations(checked)
                 if r.get('rule_id') == rule and r['person_id'] == person}
        assert codes == ({expected['validator']['code']} if name == 'broken' else set()), checked

    broken = copy.deepcopy(data)
    place(broken, same_window, [person])
    observe(broken, 'broken')

    only_one = copy.deepcopy(data)
    only_one['eligibilities'] = [entry for entry in only_one['eligibilities'] if entry['person_id'] != other]
    off = disabled(only_one, rule)
    seeds = expected['seed_robustness']['seeds']
    for seed in seeds:
        result = solve(data, seed, feasibility_only=True)
        assert result['status'] == expected['counterfactual']['candidate'], result
        candidate = feasible(data, result)
        assert {p['person_id'] for p in shift(candidate, same_window)['participants']} == {other}
        observe(candidate, 'allowed')
        blocked = solve(only_one, seed, feasibility_only=True)
        assert blocked['status'] == expected['counterfactual']['rule_on'], blocked
        candidate = feasible(off, solve(off, seed, feasibility_only=True))
        candidate['policies'] = copy.deepcopy(data['policies'])
        observe(candidate, 'broken')
    return {'assertions': {'validator', 'counterfactual', 'seed_robustness'},
            'bindings': {'quota': len(seeds)}}
