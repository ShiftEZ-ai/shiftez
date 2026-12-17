"""The same two people and duty types, with and without a midnight handover."""
from copy import deepcopy
from datetime import timedelta

from packages.domain.generation import generate
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations
from tests.golden_checks import disabled, feasible, place, register_check, shift, solve


@register_check
def check_handover(data, ids, spec):
    expected = spec['expect']
    boundary = expected['boundary']
    at = deepcopy(data)
    outgoing, incoming = (shift(at, ids[key]) for key in ('outgoing', 'incoming'))
    assert aware(outgoing['end']) - aware(incoming['start']) == timedelta(minutes=boundary['minutes'])
    place(at, outgoing['id'], [ids['p0']])
    place(at, incoming['id'], [ids['p1']])
    assert evaluate(at)['valid']

    # A rank that expires during the meeting cannot qualify either side for all fifteen minutes.
    for pid in (ids['p0'], ids['p1']):
        expired = deepcopy(at)
        [membership] = [m for m in expired['memberships'] if m['person_id'] == pid and m['category_id'] == ids['rank']]
        membership['ends_on'] = '2027-01-05'
        assert any(f['code'] == boundary['missing_code'] for f in finding_observations(evaluate(expired)))

    short = deepcopy(at)
    outgoing_short = shift(short, outgoing['id'])
    outgoing_short['end'] = (aware(outgoing_short['end']) - timedelta(minutes=1)).isoformat()
    place(short, outgoing_short['id'], [ids['p0']])
    for duty in short['shifts']:
        duty['locked'] = True
    blocked = generate(short, 5, deterministic=True)
    assert (blocked['status'], blocked['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
    [issue] = [i for i in blocked['issues'] if i['code'] == boundary['missing_code']]
    assert issue['protected'] and issue['detail']['observed_minutes'] == boundary['minutes'] - 1

    touching = deepcopy(data)
    shift(touching, outgoing['id'])['end'] = incoming['start']
    missed = deepcopy(touching)
    place(missed, outgoing['id'], [ids['p0']])
    place(missed, incoming['id'], [ids['p1']])
    [gap] = [f for f in finding_observations(evaluate(missed)) if f['severity'] == 'error']
    assert (gap['code'], gap['rule_id']) == (boundary['missing_code'], ids['handover'])
    assert gap['detail']['observed_minutes'] == 0
    assert evaluate(disabled(missed, ids['handover']))['valid'] is expected['counterfactual']['without_rule_valid']
    for duty in (outgoing, incoming):
        partial = deepcopy(missed)
        policy = next(p for p in partial['policies'] if p['id'] == ids['handover'])
        [line] = policy['definition']['rule']['lines']
        line['where']['conditions'].append({'field': 'assignment_type_ids', 'values': [duty['assignment_type_id']]})
        [problem] = [f for f in evaluate(partial)['findings'] if f['severity'] == 'error']
        assert problem['code'] == 'HANDOVER_AMBIGUOUS'
        assert solve(partial, expected['seed_robustness']['seeds'][0])['status'] == 'invalid_inputs'
    separated = deepcopy(touching)
    shift(separated, outgoing['id'])['end'] = (aware(incoming['start']) - timedelta(minutes=1)).isoformat()
    for seed in expected['seed_robustness']['seeds']:
        feasible(data, solve(data, seed))
        for invalid in (touching, separated):
            assert solve(invalid, seed)['solver_status'] == 'INFEASIBLE'
    return {'assertions': {'boundary', 'counterfactual', 'seed_robustness'}, 'bindings': {'handover': 1}}
