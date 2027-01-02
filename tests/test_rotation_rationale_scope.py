"""Skipped rotation candidates need a full dated check only if the rule can name them."""
import json
from copy import deepcopy

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain import validation
from packages.domain.patterns import rotation_decision_rationale
from packages.domain.solver_control import Cancelled
from tests.test_hotfix_placement_seniority import _id, _procedure_clinic_world
from tests.test_solver_rationale_truth import _seat


def _rotation(scope, **settings):
    data = _procedure_clinic_world(
        days=('2027-01-03', '2027-01-04', '2027-01-05'),
        people_specs=[{'id': _id(p), 'name': p} for p in 'acxbd'])
    data['shifts'] = data['shifts'][::2]
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    for shift in data['shifts']:
        shift['participants'] = [_seat(shift, _id('a'))]
    data['policies'] = [{
        'id': _id('rotation'), 'name': 'Turn', 'department_id': _id('dept-1'), 'status': 'active',
        'revision': 1, 'kind': 'duty_alternation', 'starts_on': '2027-01-04', 'ends_on': None,
        'definition': {'scope': scope, 'severity': 'advisory', 'rule': {
            'kind': 'duty_alternation', 'sequence_starts_on': '2027-01-03', **settings}}}]
    return data


def _people(*ids):
    return {'field': 'person_ids', 'values': list(ids)}


def _record_checks(monkeypatch):
    checked = []
    applies = validation.policy_applies

    def record(work, policy, pid, shift, start, end):
        if policy['kind'] == 'duty_alternation':
            checked.append(pid)
        return applies(work, policy, pid, shift, start, end)

    monkeypatch.setattr(validation, 'policy_applies', record)
    return checked


def test_named_rotation_keeps_dated_exclusions_and_prior_turns(monkeypatch):
    a, b, c, d = map(_id, 'abcd')
    scope = {'conditions': {'match': 'all', 'conditions': [
        _people(a, b, c, d, _id('missing')), {'field': 'category_ids', 'values': [_id('cat-default')]}]}}
    data = _rotation(scope, priority_groups=[{'conditions': [_people(a, b)]}, {'conditions': [_people(c, d)]}])
    next(m for m in data['memberships'] if m['person_id'] == d)['ends_on'] = '2027-01-05'
    data['availability'] = [{'id': _id('leave'), 'person_id': b, 'kind': 'approved_leave',
                             'start': '2027-01-04T10:00:00+00:00', 'end': '2027-01-04T11:00:00+00:00'}]
    data['policies'].append({
        'id': _id('limit'), 'name': 'Limit', 'department_id': _id('dept-1'), 'status': 'active',
        'revision': 1, 'kind': 'restriction', 'starts_on': '2027-01-04', 'ends_on': '2027-01-05',
        'definition': PolicyDefinition.model_validate({
            'scope': {'person_id': b}, 'severity': 'mandatory', 'strength': 'medium',
            'rule': {'kind': 'restriction'}}).model_dump(mode='json')})
    before = deepcopy(data)
    # Reference scan without the necessary-person shortcut. The scope evaluator still checks every condition.
    with monkeypatch.context() as patch:
        patch.setattr(validation, 'named_people', lambda scope: None)
        expected = rotation_decision_rationale(data)

    checked = _record_checks(monkeypatch)
    rows = rotation_decision_rationale(data)
    assert json.dumps(rows) == json.dumps(expected)
    assert data == before
    history, first, second = rows
    assert history['skipped'] == []
    assert [r['selected'][0]['prior_turns'] for r in rows] == [0, 1, 2]
    assert [{p['person_id']: [r['code'] for r in p['reasons']] for p in row['skipped']} for row in (first, second)] == [
        {b: ['UNAVAILABLE', 'RESTRICTION'], c: ['PRIORITY_TIER'], d: ['PRIORITY_TIER']},
        {b: ['ALTERNATION_SELECTED_OTHER'], c: ['PRIORITY_TIER']}]
    assert set(checked) == {a, b, c, d}
    # After eligibility, skipped checks follow snapshot order even before validity or after membership.
    skipped = [c, b, d] * len(rows)
    assert checked[-len(skipped):] == skipped


@pytest.mark.parametrize('match', ['all', 'any'])
def test_disjoint_person_lists_and_mixed_alternatives(monkeypatch, match):
    a, b, x = map(_id, 'abx')
    data = _rotation({'conditions': {'match': match, 'conditions': [_people(a, b), _people(x)]}})
    checked = _record_checks(monkeypatch)
    [row] = rotation_decision_rationale(data, focus=[data['shifts'][-1]['id']])
    assert [p['person_id'] for p in row['skipped']] == (sorted([b, x]) if match == 'any' else [])
    assert set(checked) == (set(data['people']) if match == 'any' else set())


def test_empty_intersection_still_checks_for_cancellation():
    data = _rotation({'person_id': _id('a'), 'conditions': {'conditions': [_people(_id('b'))]}})
    checks = 0

    def cancel():
        nonlocal checks
        checks += 1
        if checks == 3:  # Counting the policy, then visiting the first two duties.
            raise Cancelled

    with pytest.raises(Cancelled):
        rotation_decision_rationale({**data, '_check_budget': cancel})
