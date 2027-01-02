"""Focused contract and canonical helper tests for mandatory supervision rounds."""

import pytest
from pydantic import ValidationError

from packages.contracts.schemas import SpreadEvenly
from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.rule_lines import weakens_safety_rules
from packages.domain.score import schedule_score
from packages.domain.supervision_levelling import round_robin_finding, round_robin_pairing  # noqa: E501
from packages.domain.validation import evaluate
from tests.scheduler_departments import apply
from tests.test_supervision_distribution_and_outputs import _multi_session_supervision_data


def test_round_robin_contract_supports_week_rota_filters_and_tie_breaker():
    rule = SpreadEvenly.model_validate({
        'kind': 'spread_evenly', 'within': 'rota', 'mode': 'round_robin',
        'supervisor_conditions': {'conditions': [{'field': 'category_ids', 'values': ['senior']}]},  # noqa: E501
        'tie_breaker': 'display_name',
    })
    assert rule.within == 'rota'
    assert rule.mode == 'round_robin'
    assert rule.tie_breaker == 'display_name'


def test_round_robin_rejects_a_non_unit_gap():
    with pytest.raises(ValidationError, match='maximum gap of 1'):
        SpreadEvenly.model_validate({'kind': 'spread_evenly', 'mode': 'round_robin', 'maximum_gap': 2})  # noqa: E501


def test_round_robin_is_stricter_than_levelled_for_safety_guard():
    def policy(mode):
        rule = SpreadEvenly.model_validate({
            'kind': 'spread_evenly', 'mode': mode, 'maximum_gap': 1,
        }).model_dump(mode='json')
        return {
            'id': f'spread-{mode}', 'active': True, 'status': 'active',
            'department_id': 'd', 'starts_on': '2026-01-01',
            'definition': {'severity': 'mandatory', 'scope': {}, 'rule': rule},
        }

    round_robin = policy('round_robin')
    levelled = policy('levelled')
    assert weakens_safety_rules([round_robin], [levelled]) is True
    assert weakens_safety_rules([levelled], [round_robin]) is False


def test_round_robin_assigns_first_round_before_second_round_deterministically():
    result = round_robin_pairing(['t3', 't1', 't2', 't4'], ['s2', 's1'])
    assert result['reason'] is None
    assert result['assignment'] == {'t1': 's1', 't2': 's2', 't3': 's1', 't4': 's2'}
    assert result['counts'] == {'s1': 2, 's2': 2}


def test_round_robin_reports_exact_infeasibility_and_eligible_set():
    finding = round_robin_finding(
        ['t1', 't2'], ['s1', 's2'], {'t1': 's1', 't2': 's1'},
        eligible={'t1': {'s1'}, 't2': {'s1'}},
    )
    assert finding['reason'] == 'infeasible_imbalance'
    assert finding['eligible_supervisors'] == ['s1', 's2']
    assert finding['actual'] == {'s1': 2, 's2': 0}
    assert finding['expected'] == {'s1': 2, 's2': 0}


def test_round_robin_finding_scopes_none_and_uses_tie_breaker():
    finding = round_robin_finding(['in', 'missing'], ['s2', 's1'], {'in': 's2', 'outside': None},  # noqa: E501
                                  tie_breaker={'s1': ('a',), 's2': ('z',)})
    assert finding['reason'] == 'unpaired'
    assert finding['assigned'] == 1
    result = round_robin_pairing(['t1', 't2'], ['s2', 's1'], tie_breaker={'s1': ('a',), 's2': ('z',)})  # noqa: E501
    assert result['assignment']['t1'] == 's1'


def test_round_robin_weekly_model_deduplicates_occurrences_and_rejects_no_supervisor():
    from ortools.sat.python import cp_model
    from packages.domain.cp_sat_weekly_spread import add_weekly_spread

    policy = {'id': 'p', 'revision': 1, 'name': 'p', 'definition': {'rule': {'mode': 'round_robin'}}}  # noqa: E501
    model = cp_model.CpModel()
    add_weekly_spread(model, {}, policy, ('s',), [(1, {}, ('s', 't'))], {}, None, None, lambda: None)  # noqa: E501
    assert cp_model.CpSolver().solve(model) == cp_model.INFEASIBLE
    model = cp_model.CpModel()
    add_weekly_spread(model, {}, policy, ('s',), [(1, {'a': ((), 1)}, ('s', 't')),
                                                  (1, {'a': ((), 1)}, ('s', 't'))],
                       {'a': {('s', 't'): 1}}, None, None, lambda: None)
    assert cp_model.CpSolver().solve(model) == cp_model.OPTIMAL


def test_advisory_session_spread_scopes_supervisor_conditions_in_cp_sat(h):
    data, supervisors, trainees, trainee_category = _multi_session_supervision_data(
        h, n_supervisors=2, n_trainees=1, sessions=1, trainees_per_supervisor=1,
    )
    spread_policy = {
        'id': 'advisory-session-spread-supervisor-scope',
        'name': 'Scoped advisory session spread',
        'revision': 1,
        'department_id': data['workspace']['department_id'],
        'status': 'active',
        'active': True,
        'starts_on': '2020-01-01',
        'ends_on': None,
        'definition': {
            'severity': 'advisory',
            'strength': 'high',
            'scope': {'conditions': {'conditions': [
                {'field': 'category_ids', 'values': [trainee_category]},
            ]}},
            'rule': {
                'kind': 'spread_evenly',
                'holder': 'supervisors',
                'within': 'session',
                'mode': 'levelled',
                'maximum_gap': 1,
                'supervisor_conditions': {
                    'conditions': [{'field': 'person_ids', 'values': [supervisors[0]]}],
                },
            },
        },
    }
    data['policies'] = [spread_policy]
    data['generation_options'] = {
        'mode': 'fill_gaps', 'shortlist_width': 0, 'supervision_spread_tiebreak': False,
    }

    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    draft = apply(data, result)
    check = evaluate(draft)
    assert check['valid']
    trainee_pairs = [p for p in draft['shifts'][0]['participants'] if p['person_id'] in trainees]
    assert [p['supervisor_person_id'] for p in trainee_pairs] == [supervisors[0]]
    scored = schedule_score(draft, check, data['generation_options'])
    assert result['compiled_component_values']['rules'] == pytest.approx(
        scored['components']['rules']['value'], abs=1e-4,
    )


def test_restricted_rounds_can_reassign_a_required_place_without_losing_it():
    eligible = dict(enumerate(('B', 'AB', 'A', 'A', 'CD', 'CD')))
    result = round_robin_pairing(eligible, 'ABCD', eligible=eligible)
    assert result['reason'] is None
    assert result['counts'] == {'A': 2, 'B': 2, 'C': 1, 'D': 1}
    assert result['assignment'].keys() == eligible.keys()
    assert all(sid in eligible[tid] for tid, sid in result['assignment'].items())


def test_restricted_matching_does_not_recurse_per_trainee():
    eligible = {(str(i), 't'): ('A',) for i in range(1335)}
    eligible['last', 't'] = ('A', 'B')
    finding = round_robin_finding(eligible, 'AB', dict.fromkeys(eligible, 'A'), eligible=eligible)
    assert finding['actual'] == {'A': 1336, 'B': 0}
    assert finding['expected'] == {'A': 1335, 'B': 1}
    assert finding['reason'] == 'infeasible_imbalance'


def test_restricted_matching_respects_unequal_capacities_and_zero_places():
    eligible = {'t1': 'AB', 't2': 'AC', 't3': 'BC'}
    result = round_robin_pairing(eligible, 'ABC', eligible=eligible, capacities={'A': 0, 'B': 2, 'C': 1})
    assert result['assignment'] == {'t1': 'B', 't2': 'C', 't3': 'B'}
    assert result['counts'] == {'A': 0, 'B': 2, 'C': 1}
    assert result['reason'] == 'infeasible_imbalance'
    blocked = round_robin_pairing(eligible, 'ABC', eligible=eligible, capacities={'A': 0, 'B': 3, 'C': 0})
    assert blocked['reason'] == 'infeasible_capacity' and not blocked['assignment']
