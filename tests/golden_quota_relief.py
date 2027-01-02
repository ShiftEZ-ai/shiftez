"""Exact regular workload with a staffed and an unstaffed exempt date."""

from copy import deepcopy

from packages.domain.validation import evaluate
from tests.golden_checks import feasible, place, register_check, shift, solve
from tests.golden_safety import policy


@register_check
def check_quota_relief(data, ids, spec):
    expected = spec['expect']
    regular, control = expected['regular_work'], expected['without_relief']
    rule, person = ids['workload'], ids['person']

    def check_bounds(snapshot, actual):
        report = evaluate(snapshot, quota_only=True)['quota_report']
        assert report['complete'], report
        rows = [
            r
            for r in report['rows']
            if r['policy_id'] == rule and r['person_id'] == person
        ]
        assert sorted(r['comparison'] for r in rows) == ['maximum', 'minimum'], rows
        for row in rows:
            assert (row['amount'], row['actual']) == (regular['amount'], actual), row
            facts = row['proration']
            assert (facts['working_days'], facts['full_working_days']) == (
                regular['working_days'],
                regular['full_working_days'],
            )
            assert [
                d['date']
                for d in facts['excluded_dates']
                if d['reason'] == 'workload_relief'
            ] == regular['exempt']

    event_only = deepcopy(data)
    place(event_only, ids['event_duty'], [person])
    check_bounds(event_only, regular['event_only_actual'])

    ordinary = deepcopy(data)
    [line] = policy(ordinary, rule)['definition']['rule']['lines']
    reference = line['settings']['block_quota'].pop('relief_date_set_id')
    assert reference == ids['event']

    bindings = 0
    for seed in expected['seed_robustness']['seeds']:
        result = solve(data, seed, feasibility_only=True)
        candidate = feasible(data, result)
        for duty in regular['duties']:
            assert [
                p['person_id'] for p in shift(candidate, ids[duty])['participants']
            ] == [person]
        check_bounds(candidate, regular['actual'])

        without = solve(ordinary, seed, feasibility_only=True)
        assert without['status'] == control['status'], without
        [shortfall] = [
            item for item in without['diagnostics'] if item['code'] == control['code']
        ]
        assert (shortfall['required'], shortfall['available_upper_bound']) == (
            control['required'],
            control['available'],
        )
        bindings += int(result['status'] != without['status'])

    return {
        'assertions': {'regular_work', 'without_relief', 'seed_robustness'},
        'bindings': {'workload': bindings},
    }
