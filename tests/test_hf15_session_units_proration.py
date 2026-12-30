"""HF-15 regressions for realizable session-unit quota proration."""
from fractions import Fraction

import pytest

from packages.domain.quotas import (
    quota_bound_is_unsatisfiable,
    rounded_quota_amount,
    session_unit_quantum,
)

pytest_plugins = ('tests.test_finding_causes', 'tests.test_quota_working_day_proration')


@pytest.mark.parametrize('raw,expected', [
    (Fraction(7, 4), {'down': 1, 'nearest': 2, 'up': 2}),
    (Fraction(3, 2), {'down': 1, 'nearest': 2, 'up': 2}),
    (Fraction(21, 4), {'down': 5, 'nearest': 5, 'up': 6}),
    (Fraction(9, 2), {'down': 4, 'nearest': 5, 'up': 5}),
])
def test_session_unit_proration_rounds_to_integer_duty_units(raw, expected):
    assert {rounding: rounded_quota_amount(raw, rounding, 'session_units')
            for rounding in expected} == expected


def test_session_unit_quantum_is_rational_gcd(cause_data):
    data, _ = cause_data
    first = data['shifts'][0]['assignment_type_id']
    second = 'synthetic-second-duty-type'
    data['types'][first]['definition']['session_units'] = 1
    data['types'][second] = {**data['types'][first], 'id': second,
                             'definition': {**data['types'][first]['definition'], 'session_units': 2}}
    assert session_unit_quantum(data, {'metric': 'session_units'}) == 1
    data['types'][first]['definition']['session_units'] = 0.5
    assert session_unit_quantum(data, {'metric': 'session_units', 'assignment_type_ids': [first, second]}) == Fraction(1, 2)


@pytest.mark.parametrize('minimum,maximum', [(1.5, 1.5), (1.75, 1.75), (1.1, 1.9)])
def test_fractional_session_unit_interval_reports_empty_realizable_set(minimum, maximum):
    assert quota_bound_is_unsatisfiable(minimum, maximum, Fraction(1))


def test_session_unit_proration_report_uses_same_bound_for_both_exact_sides(working_data):
    from packages.contracts.schemas import PolicyDefinition
    from packages.domain.validation import evaluate
    from .test_finding_causes import uid

    data, pid = working_data
    data['workspace']['starts_on'] = '2026-09-30'
    type_id = data['shifts'][0]['assignment_type_id']
    data['types'][type_id]['definition']['session_units'] = 1
    data['shifts'][0]['type_snapshot']['definition']['session_units'] = 1
    rule = {
        'kind': 'block_quota', 'starts_on': '2026-09-27', 'ends_on': '2026-10-04',
        'window_alignment': 'calendar_week', 'metric': 'session_units', 'comparison': 'range',
        'amount': 7, 'maximum_amount': 7, 'rounding': 'nearest', 'proration_bounds': 'both',
        'proration_weekdays': [6, 0, 1, 2],
        'workload_mode': 'exact', 'overtime': 'exclude', 'assignment_type_ids': [type_id],
    }
    definition = PolicyDefinition.model_validate({'rule': rule, 'scope': {'person_id': pid},
                                                   'severity': 'mandatory'}).model_dump(mode='json')
    data['policies'] = [{
        'id': uid('hf15-session-unit-quota'), 'name': 'HF15 quota',
        'department_id': data['workspace']['department_id'], 'revision': 1,
        'status': 'active', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None,
        'kind': 'block_quota', 'definition': definition,
    }]
    checked = evaluate(data)
    assert checked['quota_report']['complete']
    rows = {row['comparison']: row for row in checked['quota_report']['rows']}
    assert rows['minimum']['amount'] == rows['maximum']['amount'] == 2
    assert rows['minimum']['proration']['session_unit_quantum'] == 1
    assert rows['minimum']['proration']['effective_minimum'] == rows['maximum']['proration']['effective_maximum'] == 2


def test_catalogue_check_warns_for_unsatisfiable_session_unit_bounds(h):
    from .test_rule_catalogue_api import line

    authored = line(measure='session_units', period={'kind': 'calendar_week'},
                    numbers={'min': {'value': 1.75}, 'max': {'value': 1.75}},
                    settings={'block_quota': {'metric': 'session_units'}})
    response = h.client('coordinator').post(
        '/api/rules/catalogue/workload_limit/check',
        json={'catalogue_version': 2, 'lines': [authored]},
    )
    assert response.status_code == 200, response.text
    warnings = response.json()['warnings']
    warning = next(item for item in warnings if item['kind'] == 'unsatisfiable_quota_bound')
    assert warning['minimum'] == warning['maximum'] == 1.75
    assert warning['quantum'] == 1
