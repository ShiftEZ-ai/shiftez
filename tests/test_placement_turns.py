"""Turn selection is shared only while one placement batch changes seats on fixed duties."""
from collections import Counter
from copy import deepcopy

import pytest

from packages.domain import patterns, score, validation
from tests.test_domain_validation_large_scale_speed import _multi_clinic_department, _policy


def _turns():
    data, clinics, staff = _multi_clinic_department(n_clinics=2, people_per_clinic=5, n_days=4)
    people = staff[clinics[0]]
    target = data['shifts'][3]
    dept = data['department']['id']
    priority = {'conditions': [{'field': 'person_ids', 'values': people[:2]}]}
    turns = _policy('Turns', dept, {'kind': 'duty_alternation', 'priority_groups': [priority],
                                    'sequence_starts_on': '2026-03-25'}, severity='advisory',
                    scope={'conditions': {'conditions': [
                        {'field': 'person_ids', 'values': people},
                        {'field': 'service_ids', 'values': clinics[:1]}]}})
    slot = _policy('Slot', dept, {'kind': 'slot_fairness', 'tolerance_units': 0}, severity='advisory',
                   policy_id=turns['id'], scope={'assignment_type_id': target['assignment_type_id']})
    turns['template_line'], slot['template_line'] = {'id': 'turns', 'line': 0}, {'id': 'slot', 'line': 1}
    data['policies'] = [turns, slot]
    data['fairness_history'] = {patterns.alternation_history_key(turns): {
        'until': '2026-03-26', 'people': {people[0]: {'value': 4}}}}
    data['shifts'][-1]['cancelled'] = True
    data['shifts'].reverse()
    data['focus_ids'] = [target['id']]
    return data, target, people


def _observe(monkeypatch, target):
    context, inactive, evaluate = patterns.duty_alternation_context, patterns.inactive, validation.evaluate
    calls, selections, results = Counter(), [], []

    def observe(data, policy):
        kind = policy['definition']['rule']['kind']

        def count(shift):
            calls[kind] += 1
            return inactive(shift)

        with monkeypatch.context() as patch:
            patch.setattr(patterns, 'inactive', count)
            ctx = context(data, policy)
        current = next(s for s in data['shifts'] if s['id'] == target['id'])
        duties = [s for _, rows in ctx['units'] for s in rows]
        assert all(s is current for s in duties if s['id'] == target['id'])
        selections.append((kind, [s['id'] for s in duties]))
        return ctx

    def record(trial, **kwargs):
        result = evaluate(trial, **kwargs)
        results.append(result)
        return result

    monkeypatch.setattr(patterns, 'duty_alternation_context', observe)
    monkeypatch.setattr(validation, 'evaluate', record)
    return calls, selections, results


def test_placement_selects_once_per_expanded_line_and_reads_each_trials_seats(monkeypatch):
    data, target, people = _turns()
    checked = validation.evaluate(data, session_parts=True, explain_findings=False)
    base = score.schedule_score(data, checked, limit=0)
    original = deepcopy((data, checked))
    partial = {'complete': True, 'assignment_only': True, 'previous': checked}
    calls, selections, results = _observe(monkeypatch, target)
    expected = {}
    for pid in people:
        expected.update(score.placement_effects(data, checked, target['id'], [pid], base_score=base))
    checks = dict(zip(people, results, strict=True))
    assert len({tuple((f['code'], f['person_id']) for f in check['findings']
                      if f['code'].startswith(('DUTY_ALTERNATION_', 'SLOT_'))) for check in results}) >= 3
    assert selections[0][1] != selections[1][1]
    assert all(target['id'] in duties for _, duties in selections)
    one_scan = dict.fromkeys(patterns.TURN_KINDS, len(data['shifts']))
    assert calls == {kind: n * len(people) for kind, n in one_scan.items()}
    ordinary = selections[:2]
    prepared = validation.prepare_assignment_trials({**data, '_partial': partial})
    shared = {}
    for order in (people, people[::-1]):
        results.clear()
        selections.clear()
        calls.clear()
        effects = score.placement_effects(prepared, checked, target['id'], order,
                                          base_score=base, trial_cache=shared)
        assert effects == expected
        assert results == [checks[pid] for pid in order]
        assert selections == ordinary * len(people)
        assert (data, checked) == original
        assert calls == one_scan


@pytest.mark.parametrize('capacity', [False, True])
def test_placement_reselects_dynamic_duties(monkeypatch, capacity):
    data, target, people = _turns()
    owner = people[0]
    target['series_snapshot'] = {'definition': {'default_person_ids': [owner]}}
    if capacity:
        data['focus_ids'].append(data['shifts'][1]['id'])
        target['participants'] = target['participants'][:1]
        target['capacity_slot_closures'] = [{'person_id': owner, 'capacity_slot_key': owner,
            'closure_scope': 'person_capacity', 'status': 'active',
            'effective_start': target['start'], 'effective_end': target['end']}]
    else:
        data['policies'][0]['definition']['scope']['conditions'] = {
            'conditions': [{'field': 'usual_assignee_ids', 'op': 'any', 'values': [owner]}]}
    checked = validation.evaluate(data, explain_findings=False)
    calls, selections, results = _observe(monkeypatch, target)
    expected = {}
    for pid in people[:2]:
        expected.update(score.placement_effects(data, checked, target['id'], [pid]))
    original, scans = results[:], calls.copy()
    calls.clear()
    results.clear()
    selections.clear()
    assert score.placement_effects(data, checked, target['id'], people[:2]) == expected
    assert results == original
    assert calls['duty_alternation'] == scans['duty_alternation'] > 0
    if capacity:
        assert calls == scans
        assert [target['id'] in duties for _, duties in selections] == [False, False, True, True]


def test_placement_turns_preserve_checkpoints_and_cancellation(monkeypatch):
    data, target, people = _turns()
    checked = validation.evaluate(data, explain_findings=False)
    _, selections, results = _observe(monkeypatch, target)

    def run(check):
        selections.clear()
        results.clear()
        return score.placement_effects({**data, '_check_budget': check}, checked, target['id'], people)

    def record():
        checkpoints.append((len(results), len(selections)))

    checkpoints = []
    evaluate = validation.evaluate
    with monkeypatch.context() as patch:
        def ordinary(trial, **kwargs):
            return evaluate(trial.view(_placement_turns=None), **kwargs)
        patch.setattr(validation, 'evaluate', ordinary)
        expected = run(record)
    ordinary_calls = checkpoints[:]
    checkpoints.clear()
    assert run(record) == expected
    assert checkpoints == ordinary_calls
    checkpoints.clear()

    def cancel():
        record()
        if checkpoints[-1] == (1, 4):
            raise TimeoutError('second trial')

    with pytest.raises(TimeoutError, match='second trial'):
        run(cancel)
    assert checkpoints == ordinary_calls[:len(checkpoints)]
