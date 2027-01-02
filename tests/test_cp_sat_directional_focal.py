"""Ordered pair selection must preserve the exact constraints built for rest and succession."""
from copy import deepcopy

import pytest
from ortools.sat.python import cp_model

from packages.contracts.schemas import GenerationOptions
from packages.domain import candidate_evidence, cp_sat, validation
from packages.domain.conditions import EvaluationSnapshot
from packages.domain.solver_control import Cancelled, SolverControl
from packages.domain.time import aware
from tests.rota_strategies import CLINIC, DEPARTMENT, policy, snapshot, uid


def _where(kind):
    return {'match': 'all', 'conditions': [
        {'field': 'assignment_type_ids', 'op': 'any', 'values': [uid(kind)]}]}


def _rota(duties, *, first='2027-03-27', **changes):
    return snapshot({
        'first': first, 'zone': 'Europe/London', 'people': 1, 'duties': duties,
        'cover': {kind: [1, 1] for kind in ('night', 'late', 'day')},
        'placed': [], 'leave': [], 'rules': [], **changes,
    })


def _prepare(data, control, feasibility=False):
    return cp_sat._prepare(data, 10, 1, control, GenerationOptions(mode='rebalance'),
                           feasibility, False, deterministic=True)


def test_directional_selection_checks_each_side_at_most_once_per_position(monkeypatch):
    # Parallel duties overlap, so no downstream rest pair needs a predicate check.
    count = 16
    data = _rota([[0, 'day']] * count)
    data['policies'].append(policy('rest', {'kind': 'min_rest', 'hours': 1,
                                            'from_where': _where('day'), 'to_where': _where('day')}))
    calls = []
    matches = validation.session_matches

    def track(view, scope, shift):
        if scope.get('conditions') and set(scope) == {'conditions'}:
            calls.append((id(scope), shift['id']))
        return matches(view, scope, shift)

    monkeypatch.setattr(validation, 'session_matches', track)
    prepared = _prepare(data, SolverControl())
    assert len(prepared['decisions']) == count
    assert len(calls) == len(set(calls)) == 2 * count
    assert len({scope for scope, _ in calls}) == 2
    assert {sid for _, sid in calls} == set(data['focus_ids'])


def _all_pairs(data, rule, pid, rows):
    """Reference enumeration. Probe each run side on its own with an unrestricted target."""
    focal = set()
    for i, left in enumerate(rows):
        for right in rows[i + 1:]:
            if validation.pair_matches(data, rule, pid, left, right):
                focal.update((left[0]['id'], right[0]['id']))
    definition = rule['definition']
    conditions = definition['rule']

    def probe(side):
        selector = {**conditions, 'from_where': conditions.get(side), 'to_where': None}
        return {**rule, 'definition': {**definition, 'rule': selector}}

    source, target = probe('from_where'), probe('to_where')

    def identity(row):
        if row[0]['id'].startswith('external:'):
            return False, False
        return (validation.pair_matches(data, source, pid, row, row),
                conditions.get('to_where') is None or validation.pair_matches(data, target, pid, row, row))

    return focal, identity


@pytest.mark.parametrize('sides', [
    {'from_where': _where('night'), 'to_where': _where('day')},
    {'from_where': _where('night')}, {'to_where': _where('day')},
    {'from_where': None}, {'to_where': None}, {'from_where': None, 'to_where': None},
    {'from_where': _where('day'), 'to_where': _where('day')},
    {'from_where': _where('absent'), 'to_where': _where('day')},
])
def test_ordered_endpoints_and_run_identities(sides):
    data = _rota([[0, 'night'], [1, 'day'], [1, 'late'], [2, 'day']])
    rule = policy('rest', {'kind': 'min_rest', 'hours': 11},
                  {'assignment_type_id': uid('late'), 'person_id': uid('p0')})
    rule['definition']['rule'].update(sides)  # Exercise explicit nulls as well as absent keys.
    rule['ends_on'] = '2027-03-29'
    rows = [(s, {'overtime': False}, aware(s['start']), aware(s['end']), i)
            for i, s in enumerate(data['shifts'])]
    night, day, late, expired = rows
    extra = (day[0], {'overtime': True, 'team_lead': True}, day[2], day[3], 4)
    tied = (night[0], night[1], day[2], day[3], 5)
    original = deepcopy((data, rule, rows, extra, tied))
    for ordered in ([], [day], rows, rows[::-1], [day, extra], [day, night, day],
                    [tied, day, extra, late], [day, tied], [night, late, expired, day, night]):
        view = EvaluationSnapshot({**data, '_policy_applies_cache': {}})
        focal, identity = cp_sat._directional_focal(view, rule, uid('p0'), ordered)
        expected, reference = _all_pairs(data, rule, uid('p0'), ordered)
        assert focal == expected
        assert [identity(r) for r in ordered] == [reference(r) for r in ordered]
    assert (data, rule, rows, extra, tied) == original


def test_no_target_without_an_earlier_source_and_no_self_pair(monkeypatch):
    data = _rota([[0, 'day'], [1, 'night']])
    rule = policy('rest', {'kind': 'min_rest', 'hours': 11,
                           'from_where': _where('night'), 'to_where': _where('day')})
    rows = [(s, {}, aware(s['start']), aware(s['end'])) for s in data['shifts']]
    calls = []
    matches = validation.session_matches

    def track(view, scope, shift):
        if scope.get('conditions'):
            calls.append((shift['id'], scope['conditions']['conditions'][0]['values']))
        return matches(view, scope, shift)

    monkeypatch.setattr(validation, 'session_matches', track)
    assert not cp_sat._directional_focal(data, rule, uid('p0'), rows)[0]
    assert calls == [(uid('d0'), [uid('night')])]


def test_shared_policy_id_does_not_share_selectors_or_classify_external_work():
    data = _rota([[0, 'night']])
    view = EvaluationSnapshot({**data, '_policy_applies_cache': {}})
    shift = data['shifts'][0]
    row = (shift, {}, aware(shift['start']), aware(shift['end']))
    external = ({'id': 'external:other'}, {}, row[2], row[3])
    rule = {'kind': 'min_rest', 'hours': 11, 'from_where': _where('night')}
    unrestricted = policy('rest', rule)
    narrowed = policy('rest', {**rule, 'to_where': _where('day')})
    focal, identity = cp_sat._directional_focal(view, unrestricted, uid('p0'), [row])
    assert not focal
    assert identity(external) == (False, False)
    assert validation.pair_matches(view, unrestricted, uid('p0'), row, external)
    assert not validation.pair_matches(view, narrowed, uid('p0'), row, external)
    assert validation.pair_matches(view, unrestricted, uid('p0'), row, external)


def _scenario(case):
    rest = {'kind': 'min_rest', 'hours': 13}
    transition = {'kind': 'forbidden_transition', 'from_type_ids': [uid('night')], 'to_type_ids': [uid('day')]}
    if case == 'external':
        data = _rota([[0, 'night']])
        data['availability'] = [{'id': uid('outside'), 'kind': 'external_commitment', 'person_id': uid('p0'),
                                 'start': '2027-03-28T10:00:00+00:00', 'end': '2027-03-28T14:00:00+00:00'}]
        data['policies'] = [policy('next', {**transition, 'from_where': _where('night')})]
    elif case == 'border':
        data = _rota([[0, 'day'], [2, 'late']], first='2026-10-25',
                     neighbours=[[-1, 'night', 0], [-3, 'night', 0]], leave=[[0, 2]])
        data['policies'] = [policy('next', {**transition, 'from_where': _where('night'),
                                            'to_where': _where('day')})]
    elif case == 'hidden':
        data = _rota([[0, 'day'], [0, 'late'], [0, 'night']])
        data['shifts'][1].update(start='2027-03-27T17:00:00+00:00', end='2027-03-27T18:00:00+00:00')
        data['policies'] = [policy('gap', {**rest, 'from_where': _where('day'), 'to_where': _where('night')})]
    elif case == 'symmetric':
        data = _rota([[0, 'night'], [1, 'day']])
        data['policies'] = [policy('either', rest, {'assignment_type_id': uid('day')}), policy('next', transition)]
    elif case == 'dates':
        # A holiday night beside an external commitment, with duties on other rotas and the clock change.
        data = _rota([[0, 'night'], [1, 'night'], [2, 'day'], [3, 'night'], [4, 'day']], people=2,
                     neighbours=[[-1, 'night', 0], [-2, 'day', 1]])
        data['availability'] = [{'id': uid('outside'), 'kind': 'external_commitment', 'person_id': uid('p0'),
                                 'start': '2027-03-29T10:00:00+00:00', 'end': '2027-03-29T14:00:00+00:00'}]
        data['quota_context'] = {'start': '2026-12-01T00:00:00+00:00', 'end': '2028-02-01T00:00:00+00:00',
                                 'complete': True}
        holiday = uid('holiday')
        data['date_sets'] = {holiday: {'id': holiday, 'department_id': DEPARTMENT, 'name': 'Holiday', 'active': True, 'entries': [{
            'id': uid('holiday entry'), 'name': 'Holiday', 'repeat': 'once', 'first_day': '2027-03-28',
            'last_day': '2027-03-29', 'last_day_of_month': False, 'overrides': []}]}}
        on_holiday = {'match': 'all', 'conditions': [{'field': 'date_set_ids', 'op': 'any', 'values': [holiday]}]}
        data['policies'] = [
            policy('rest', {**rest, 'from_where': on_holiday}),
            policy('next', {**transition, 'from_where': _where('night'), 'to_where': on_holiday}),
            policy('hours', {'kind': 'max_hours', 'hours': 30, 'window': 'week'}),
            policy('one each', {'kind': 'block_quota', 'starts_on': '2027-01-01', 'ends_on': '2028-01-01',
                                'metric': 'duties', 'comparison': 'minimum', 'amount': 1, 'independent_minimum': True,
                                'window_alignment': 'date_set_occurrence', 'date_set_id': holiday}),
        ]
    else:
        data = _rota([[0, 'night'], [0, 'night'], [1, 'day'], [1, 'day']], people=2,
                     first=case, neighbours=[[-1, 'night', 0], [-3, 'night', 0]], placed=[[0, 1]])
        data['shifts'][0]['participants'][0].update(fixed=True, overtime=True)
        second = uid('second')
        data['services'][second] = {**data['services'][CLINIC], 'id': second}
        data['eligibilities'].extend([{**row, 'id': uid(row['id']), 'service_id': second}
                                      for row in data['eligibilities']])
        data['shifts'][1]['service_ids'] = [second]
        source = {'conditions': [{'field': 'service_ids', 'op': 'any', 'values': [CLINIC]}]}
        data['policies'] = [
            policy('rest', {**rest, 'from_where': source, 'to_where': _where('day')}),
            policy('next', {**transition, 'overtime_only': True, 'to_where': _where('day')}),
            policy('both modes', {'kind': 'allocation_overtime'}, severity='advisory'),
        ]
    return data


def _objectives(prepared):
    result = []
    for terms in prepared['objectives']:
        flat = cp_model.FlatIntExpr(cp_model.LinearExpr.sum(terms))
        result.append(([v.index for v in flat.vars], list(flat.coeffs), flat.offset))
    return result


@pytest.mark.parametrize('case', ['external', 'border', 'hidden', 'symmetric', 'dates', '2027-03-27', '2026-10-24'])
@pytest.mark.parametrize('feasibility', [False, True])
def test_prepared_model_matches_all_pairs(case, feasibility, tmp_path, monkeypatch):
    monkeypatch.setattr(candidate_evidence, 'clock_now', lambda: aware('2026-01-01T00:00:00+00:00'))
    data = _scenario(case)
    original = deepcopy(data)
    checks = []
    actual = _prepare(data, SolverControl(check_budget=lambda: checks.append(1)), feasibility)
    assert data == original
    baseline = []
    monkeypatch.setattr(cp_sat, '_directional_focal', _all_pairs)
    expected = _prepare(data, SolverControl(check_budget=lambda: baseline.append(1)), feasibility)
    assert data == original
    assert checks and checks == baseline
    assert actual['evidence']
    for key in ('evidence', 'shortages', 'decisions', 'participants', 'score_program', 'objective_order', 'result'):
        assert actual[key] == expected[key], key
    assert _objectives(actual) == _objectives(expected)
    assert bool(actual['score_program']) == (not feasibility)
    references = actual['data']['_solver_provenance']
    assert list(references.items()) == list(expected['data']['_solver_provenance'].items())
    assert {r['name'] for r in references.values()} == {
        p['name'] for p in data['policies'] if p['definition']['severity'] == 'mandatory'}
    if case == 'hidden':
        assert [r['session_ids'] for r in references.values()] == [sorted([uid('d0'), uid('d2')])]
    if case == 'external':
        assert [r['session_ids'] for r in references.values()] == [[uid('d0')]]
    if case == 'border':
        assert [r['session_ids'] for r in references.values()] == [sorted([uid('n0'), uid('d0')])]
        assert [r['shift_id'] for r in actual['shortages']] == [uid('d1')]
    if case == 'dates':
        held = {(r['name'], tuple(r['session_ids'])) for r in references.values() if r['name'] in ('rest', 'next')}
        # The holiday night meets the next day duty and the external commitment. The later night is an ordinary one.
        pair = tuple(sorted([uid('d1'), uid('d2')]))
        assert held == {('rest', pair), ('rest', (uid('d1'), 'external:' + uid('outside'))), ('next', pair)}
    for name, prepared in [('actual', actual), ('expected', expected)]:
        assert prepared['model'].export_to_file(str(tmp_path / f'{name}.bin'))
    binary = (tmp_path / 'expected.bin').read_bytes()
    assert binary and (tmp_path / 'actual.bin').read_bytes() == binary


def test_cancellation_after_focal_selection_precedes_grouping(monkeypatch):
    data = _scenario('hidden')
    original = deepcopy(data)
    select = cp_sat._directional_focal
    selected = False

    def mark(*args):
        nonlocal selected
        result = select(*args)
        selected = True
        return result

    monkeypatch.setattr(cp_sat, '_directional_focal', mark)
    monkeypatch.setattr(cp_sat, 'runs', lambda *args: pytest.fail('grouped rows after cancellation'))
    with pytest.raises(Cancelled):
        _prepare(data, SolverControl(cancelled=lambda: selected))
    assert selected and data == original
