"""Placement trials must keep every finding while grouping unchanged cover evidence once."""
from collections import Counter
from copy import deepcopy

import pytest

from packages.domain import score, validation
from tests.test_domain_validation_large_scale_speed import _multi_clinic_department


@pytest.mark.parametrize('assignment_only', [True, False])
def test_placement_regroups_only_changed_coverage(monkeypatch, assignment_only):
    data, clinics, staff = _multi_clinic_department(n_clinics=3, people_per_clinic=5, n_days=3)
    target = data['shifts'][1]
    supervisor, alternate, trainee, candidate, other_trainee = staff[clinics[1]]
    target['participants'][1]['supervisor_person_id'] = supervisor
    proposal = {'participation': 'trainee', 'supervisor_person_id': supervisor, 'overtime': True}
    # Two independently checked lines of one rule on an unaffected clinic.
    first, second = data['policies'][:2]
    second['id'] = first['id']
    first['template_line'], second['template_line'] = {'line': 0}, {'line': 1}
    if assignment_only:
        # Only this person's trial must include their other duty in the leave check.
        data['availability'].append({'id': 'absence', 'person_id': supervisor, 'kind': 'approved_leave',
                                     'start': target['start'], 'end': target['end']})
    checked = validation.evaluate(data, session_parts=True, explain_findings=False)
    base = score.schedule_score(data, checked, limit=0)
    original = deepcopy((data, checked))
    other = data['shifts'][4]['id']
    gaps = [f for f in checked['findings'] if f['code'] == 'SCOPED_COVERAGE_GAP' and f['shift_id'] == other]
    assert gaps and any(f['detail'].get('derived_findings') for f in gaps)
    people = [supervisor, candidate, trainee, alternate, other_trainee]
    partial = {'complete': True, 'assignment_only': assignment_only, 'previous': checked,
               'shifts': {s['id'] for s in data['shifts'] if s['start'] == target['start']},
               'people': set(data['people'])}
    options = {'proposals': {candidate: proposal}, 'base_score': base}
    results, scopes, calls = [], [], Counter()
    evaluate, observations = validation.evaluate, validation.finding_observations

    def record(trial, **kwargs):
        result = evaluate(trial, **kwargs)
        results.append(result)
        if '_partial' in trial:
            scopes.append(trial['_partial']['shifts'])
        return result

    def count(check):
        rows = check.get('findings', [])
        if len(rows) == 1 and any(rows[0] is gap for gap in gaps):
            calls[id(rows[0])] += 1
        return observations(check)

    monkeypatch.setattr(validation, 'evaluate', record)
    expected = score.placement_effects(data, checked, target['id'], people, **options)
    full = dict(zip(people, results, strict=True))
    assert any(f['code'] == 'LEAD_GAP' and f['shift_id'] == target['id'] for f in full[supervisor]['findings'])
    assert full[supervisor]['coverage'] != full[candidate]['coverage']
    monkeypatch.setattr(validation, 'finding_observations', count)
    shared = {}
    for order in (people, people[::-1]):
        scopes.clear()
        calls.clear()
        results.clear()
        effects = score.placement_effects({**data, '_partial': partial}, checked, target['id'], order,
                                          trial_cache=shared, **options)
        assert effects == expected
        assert results == [full[pid] for pid in order]
        assert (data, checked) == original
        if assignment_only:
            assert scopes[order.index(supervisor)] > scopes[order.index(candidate)]
        assert calls == {id(gap): 1 for gap in gaps}


def test_placement_gap_keys_preserve_collisions_tiers_and_nested_evidence():
    def policy(line, scope):
        return {'id': 'rule', 'template_line': {'line': line}, 'definition': {'scope': scope}}

    def gap(line, **extra):
        return {'code': 'SCOPED_COVERAGE_GAP', 'rule_id': 'rule', 'severity': 'error',
                'shift_id': 'session', 'start': '08:00', 'end': '12:00', 'person_id': None,
                'detail': {'line': line, 'required': 3, 'available': 1, 'evidence': {'ids': [line]}, **extra}}

    named = {'person_id': 'person'}
    data = {'policies': [policy(0, named), policy(1, {})]}
    changed = {'policies': [policy(0, {}), policy(1, named)]}
    [stored] = validation.checked_findings([gap(0), gap(1)], data)
    original = deepcopy(stored)
    retained = {id(stored): stored}
    keys = {}
    assert validation.checked_findings([stored], data, retained=retained, gap_keys=keys) == [stored]
    assert keys[id(stored)]
    # A fresh observation may arrive on either side, including inside a different kind of group.
    extra = gap(2, required=7)
    nested = {**gap(3, derived_findings=[extra]), 'code': 'SCOPED_PARTICIPANT_LIMIT'}
    different = gap(4, transfer_id='different')
    for rows in ([stored, extra], [extra, stored], [nested, stored], [stored, nested],
                 [stored, stored], [different, stored], [stored, different]):
        expected = validation.checked_findings(rows, data, retained=retained)
        assert validation.checked_findings(rows, data, retained=retained, gap_keys=keys) == expected
    [new] = validation.checked_findings([stored], changed, retained=retained, gap_keys={})
    assert new == validation.checked_findings([gap(0), gap(1)], changed)[0]
    assert new['detail']['line'] == 1 and new['detail']['rule_tier'] == 3
    assert stored == original
    reordered = deepcopy(stored)
    detail = reordered['detail']
    detail['line'] = detail.pop('line')
    retained = {id(reordered): reordered}
    expected = validation.checked_findings([reordered], data, retained=retained)
    assert repr(validation.checked_findings([reordered], data, retained=retained, gap_keys={})) == repr(expected)

    for update in ({'finding_key': 'stale'}, {'start': '09:00'}, {'detail': {'line': 2, 'required': 5}}):
        incomplete = deepcopy(stored)
        child = incomplete['detail']['derived_findings'][0]
        child.update(update)
        if 'detail' in update:
            del child['finding_key']
        before = deepcopy(incomplete)
        retained = {id(incomplete): incomplete}
        expected = validation.checked_findings([incomplete], data, retained=retained)
        assert expected != [incomplete]
        keys = {}
        for _ in range(2):
            assert validation.checked_findings([incomplete], data, retained=retained, gap_keys=keys) == expected
        assert incomplete == before


def test_placement_keeps_budget_checks_and_rejects_obsolete_parts(monkeypatch):
    data, clinics, staff = _multi_clinic_department(n_clinics=2, people_per_clinic=5, n_days=2)
    target = data['shifts'][1]['id']
    people = staff[clinics[1]]
    checked = validation.evaluate(data, session_parts=True, explain_findings=False)
    base = score.schedule_score(data, checked, limit=0)
    partial = {'complete': True, 'assignment_only': True, 'previous': checked}
    checkpoints = []
    evaluate = validation.evaluate

    def run(previous, check):
        trial = {**data, '_check_budget': check, '_partial': {**partial, 'previous': previous}}
        return score.placement_effects(trial, checked, target, people, base_score=base)

    def ordinary(trial, **kwargs):
        kwargs.pop('_placement_gap_keys', None)
        return evaluate(trial, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(validation, 'evaluate', ordinary)
        expected = run(checked, lambda: checkpoints.append(1))
    calls = []
    assert run(checked, lambda: calls.append(1)) == expected
    assert len(calls) == len(checkpoints) > len(people)

    def cancel():
        if len(calls) == 1:
            raise TimeoutError('last checkpoint')
        calls.pop()

    with pytest.raises(TimeoutError, match='last checkpoint'):
        run(checked, cancel)
    obsolete = {**checked, 'contracts': {}, 'findings': [], '_session_parts': []}
    assert run(obsolete, lambda: None) == score.placement_effects(data, checked, target, people, base_score=base)
