"""Golden witness for selecting a date set on an exact workload quota."""
from copy import deepcopy

from packages.domain.validation import evaluate
from tests.golden_checks import feasible, place, register_check, solve


@register_check
def check_quota_occurrence(data, ids, spec):
    expected = spec['expect']

    def check_window(draft, key):
        report = evaluate(draft)['quota_report']
        assert report['complete'], report
        rows = [row for row in report['rows'] if row['policy_id'] == ids['workload']]
        assert sorted(row['comparison'] for row in rows) == ['maximum', 'minimum']
        [entry] = draft['date_sets'][ids[key]]['entries']
        window = expected[key]
        for row in rows:
            assert row['person_id'] == ids['p0']
            assert row['occurrence'] == {'set_id': ids[key], 'entry_id': entry['id']}
            assert (row['starts_on'], row['ends_on']) == (window['starts_on'], window['ends_on'])
            assert (row['amount'], row['actual']) == (expected['selected']['actual'], window['actual'])
            assert row['status'] == (window['minimum'] if row['comparison'] == 'minimum' else 'met')

    later = deepcopy(data)
    [policy] = [p for p in later['policies'] if p['id'] == ids['workload']]
    [line] = policy['definition']['rule']['lines']
    line['settings']['block_quota']['date_set_id'] = ids['later']
    for source, key in ((data, 'selected'), (later, 'later')):
        draft = deepcopy(source)
        for duty in ('first', 'middle', 'last'):
            place(draft, ids[duty], [ids['p0']])
        check_window(draft, key)

    bindings = 0
    for seed in expected['seed_robustness']['seeds']:
        selected = solve(data, seed, feasibility_only=True)
        check_window(feasible(data, selected), 'selected')
        control = solve(later, seed, feasibility_only=True)
        assert control['status'] == expected['later']['solver'], control
        bindings += int(selected['status'] != control['status'])
    return {'assertions': {'selected', 'later', 'seed_robustness'}, 'bindings': {'workload': bindings}}
