"""Only movable bookings can need a transition preference during preparation."""
from unittest.mock import Mock

import pytest

from packages.contracts.schemas import GenerationOptions
from packages.domain import cp_sat, solver_resume
from packages.domain.solver_control import SolverControl
from packages.domain.solver_provenance import policy_id
from tests.rota_strategies import policy, snapshot, uid


def draft(placed=()):
    return snapshot({
        'first': '2027-06-01', 'zone': 'UTC', 'people': 2, 'duties': [[0, 'day'], [1, 'day']],
        'cover': {'day': [1, 1]}, 'placed': placed, 'leave': [],
        'rules': [({'kind': 'forbidden_transition', 'from_type_ids': ['day'], 'to_type_ids': ['day'],
                    'protected_side': 'later'}, None)],
    })


@pytest.mark.parametrize(('mode', 'placed'), [('rebalance', []), ('fill_gaps', [[0, 0], [1, 1]])])
def test_kept_bookings_need_only_protected_validation(monkeypatch, mode, placed):
    data = draft(placed)
    evaluate = Mock(wraps=cp_sat.evaluate)
    monkeypatch.setattr(cp_sat, 'evaluate', evaluate)
    prepared = cp_sat._prepare(data, 3, 1, SolverControl(), GenerationOptions(mode=mode), False, False)
    assert evaluate.call_count == 1
    assert evaluate.call_args.args[0]['_reuse_supervision_commitments']
    assert prepared['original_validation'] is None
    assert 'transition_protection' not in prepared['objective_order']
    # The hard prohibition still applies to both people, including new choices.
    assert sum(policy_id(c.name) == data['policies'][0]['id'] for c in prepared['model'].proto.constraints) == 2


def test_locked_gaps_still_use_the_original_duty_order():
    data = draft()
    for duty in data['shifts']:
        duty['locked'] = True
    data['shifts'].sort(key=lambda s: s['id'], reverse=True)
    prepared = cp_sat._prepare(data, 3, 1, SolverControl(), GenerationOptions(), False, False)
    gaps = [('COVERAGE_GAP', s['id']) for s in data['shifts']]
    assert [(f['code'], f['shift_id']) for f in prepared['original_validation']['findings']] == gaps
    assert [(f['code'], f['shift_id']) for f in prepared['result']['issues']] == gaps[::-1]


def test_movable_conflict_still_costs_the_earlier_booking():
    data = draft([[0, 0], [1, 0]])
    prepared = cp_sat._prepare(data, 3, 1, SolverControl(), GenerationOptions(mode='rebalance'), False, False)
    tier = prepared['objective_order'].index('transition_protection')
    [cost] = prepared['objectives'][tier]
    assert cost.index == prepared['choices'][uid('d0'), uid('p0')].index


def test_kept_booking_promoted_to_lead_still_gets_a_removal_reason_after_resume(monkeypatch):
    data = draft([[0, 0], [1, 1]])
    data['policies'].append(policy('lead', {'kind': 'team_lead_requirement', 'minimum': 1}))
    options = GenerationOptions(mode='fill_gaps')
    data['generation_options'] = options.model_dump(mode='json')
    prepared = cp_sat._prepare(data, 3, 1, SolverControl(), options, False, False)
    key = solver_resume.resume_key(data, options, False, False)
    state = solver_resume.compress_state(solver_resume.prepared_state(key, prepared))
    evaluate = Mock(wraps=cp_sat.evaluate)
    monkeypatch.setattr(cp_sat, 'evaluate', evaluate)
    result = cp_sat.generate(data, 3, deterministic=True, resume_state=state)
    assert result['preparation_reused'] and result['status'] == 'candidate_feasible'
    # Both changed bookings share one on-demand check of the original, unsorted draft.
    assert sum(call.args[0]['shifts'] is data['shifts'] for call in evaluate.call_args_list) == 1
    assert {(a['shift_id'], a['participant']['person_id'], a['participant']['team_lead'])
            for a in result['additions']} == {(uid('d0'), uid('p0'), True), (uid('d1'), uid('p1'), True)}
    assert [r['reason'] for r in result['removals']] == ['Rebalanced automatic proposal'] * 2
