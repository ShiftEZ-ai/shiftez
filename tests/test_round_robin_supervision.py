"""Focused contract and canonical helper tests for mandatory supervision rounds."""

import pytest
from pydantic import ValidationError

from packages.contracts.schemas import SpreadEvenly
from packages.domain.supervision_levelling import round_robin_finding, round_robin_pairing


def test_round_robin_contract_supports_week_rota_filters_and_tie_breaker():
    rule = SpreadEvenly.model_validate({
        'kind': 'spread_evenly', 'within': 'rota', 'mode': 'round_robin',
        'supervisor_conditions': {'conditions': [{'field': 'category_ids', 'values': ['senior']}]},
        'tie_breaker': 'display_name',
    })
    assert rule.within == 'rota'
    assert rule.mode == 'round_robin'
    assert rule.tie_breaker == 'display_name'


def test_round_robin_rejects_a_non_unit_gap():
    with pytest.raises(ValidationError, match='maximum gap of 1'):
        SpreadEvenly.model_validate({'kind': 'spread_evenly', 'mode': 'round_robin', 'maximum_gap': 2})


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
