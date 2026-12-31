from typing import get_args

import pytest

from packages.contracts.schemas import COMBINING_OPERATOR_BY_KIND, PRIMITIVE_MODELS, PrimitiveKind
from packages.domain.recurrence import absence_closure_policy_for


def _data():
    return {
        'organisation': {'timezone': 'UTC'},
        'locations': {
            'hospital': {'parent_id': None},
            'east': {'parent_id': 'hospital'},
            'icu': {'parent_id': 'east'},
            'room-b': {'parent_id': 'hospital'},
        },
        'types': {'type': {'department_id': 'dept'}},
        'workspace': {'department_id': 'dept'},
    }


def _shift(location='icu', services=('clinic-a',)):
    return {
        'start': '2026-01-01T09:00:00+00:00',
        'end': '2026-01-01T10:00:00+00:00',
        'location_id': location,
        'assignment_type_id': 'type',
        'service_ids': list(services),
    }


def _policy(policy_id, scope, *, allow_closure):
    return {
        'id': policy_id,
        'status': 'active',
        'department_id': 'dept',
        'definition': {
            'scope': scope,
            'rule': {'kind': 'absence_closure', 'allow_closure': allow_closure},
        },
    }


def test_absence_closure_uses_nearest_location_scope():
    data = _data()
    policies = [_policy('hospital', {'location_id': 'hospital'}, allow_closure=False),
                _policy('icu', {'location_id': 'icu'}, allow_closure=True)]
    assert absence_closure_policy_for(data, _shift('icu'), policies=policies)['allow_closure'] is True
    assert absence_closure_policy_for(data, _shift('east'), policies=policies)['allow_closure'] is False
    assert absence_closure_policy_for(data, _shift('room-b'), policies=policies)['allow_closure'] is False


def test_absence_closure_nearest_scope_can_disable_parent_allowance():
    data = _data()
    policies = [_policy('hospital', {'location_id': 'hospital'}, allow_closure=True),
                _policy('icu', {'location_id': 'icu'}, allow_closure=False)]
    assert absence_closure_policy_for(data, _shift('icu'), policies=policies)['allow_closure'] is False
    assert absence_closure_policy_for(data, _shift('room-b'), policies=policies)['allow_closure'] is True


def test_absence_closure_incomparable_scopes_fail_closed():
    data = _data()
    policies = [_policy('clinic', {'service_ids': ['clinic-a']}, allow_closure=True),
                _policy('room', {'location_id': 'room-b'}, allow_closure=False)]
    result = absence_closure_policy_for(data, _shift('room-b'), policies=policies)
    assert result['allow_closure'] is False
    assert set(result['governing_policy_ids']) == {'clinic', 'room'}


def test_every_primitive_kind_has_one_valid_combining_operator():
    valid = {'strictest_binds', 'partitioned_subject_override', 'nearest_scope_setting', 'objective_pool'}
    kinds = {get_args(model.model_fields['kind'].annotation)[0] for model in PRIMITIVE_MODELS}
    assert set(get_args(PrimitiveKind)) == kinds
    assert set(COMBINING_OPERATOR_BY_KIND) == kinds
    assert set(COMBINING_OPERATOR_BY_KIND.values()) <= valid
    assert {kind for kind, operator in COMBINING_OPERATOR_BY_KIND.items()
            if operator == 'strictest_binds'} == {
                'restriction', 'min_rest', 'handover_overlap', 'forbidden_transition',
                'max_consecutive_duty_days', 'rest_after_duty_run', 'minimum_cover',
                'maximum_participants', 'supervision_limit', 'spread_evenly',
                'team_lead_requirement', 'day_pairing_limit',
            }
    assert {kind for kind, operator in COMBINING_OPERATOR_BY_KIND.items()
            if operator == 'partitioned_subject_override'} == {
                'max_hours', 'max_duties', 'max_consecutive_days', 'max_consecutive_weekends',
                'travel_buffer', 'block_quota', 'supervision_continuity',
            }
    assert {kind for kind, operator in COMBINING_OPERATOR_BY_KIND.items()
            if operator == 'nearest_scope_setting'} == {'absence_closure'}
    assert {kind for kind, operator in COMBINING_OPERATOR_BY_KIND.items()
            if operator == 'objective_pool'} == {
                'allocation_preference', 'allocation_overtime', 'run_length', 'days_off_run',
                'weekend_shape', 'shift_succession', 'together_apart', 'duty_alternation',
                'balance_goal', 'staffing_combinations', 'weekday_rotation', 'slot_fairness',
            }



def test_allocation_priority_trace_reports_additive_matching_rules(monkeypatch):
    from packages.domain import generation

    parent = {
        'id': 'parent-pref', 'name': 'Hospital preference',
        'definition': {'scope': {'location_id': 'hospital'}, 'rule': {'kind': 'allocation_preference', 'priority': 10}},
    }
    child = {
        'id': 'child-pref', 'name': 'ICU preference',
        'definition': {'scope': {'location_id': 'icu'}, 'rule': {'kind': 'allocation_preference', 'priority': 5}},
    }
    data = {**_data(), 'policies': [parent, child], 'generation_options': {}}
    shift = _shift('icu') | {'id': 'shift', 'participants': []}
    monkeypatch.setattr(generation, 'allocation_index', lambda *_args: {'rules': [parent, child]})
    monkeypatch.setattr(generation, 'allocation_policy_matches', lambda *_args: True)
    rows = generation.allocation_priority_contributions(data, shift, 'person')
    assert [row['contribution'] for row in rows] == [10, 5]
    assert sum(row['contribution'] for row in rows) == 15
    assert [row['policy_id'] for row in rows] == ['parent-pref', 'child-pref']


def test_rule_explainer_surfaces_ancestor_priority_sum():
    from packages.domain.rule_explainer import _allocation_priority_explanations

    parent = {'id': 'parent-pref', 'status': 'active', 'department_id': 'dept',
              'definition': {'scope': {'location_id': 'hospital'},
                             'rule': {'kind': 'allocation_preference', 'priority': 10}}}
    child = {'id': 'child-pref', 'status': 'active', 'department_id': 'dept',
             'definition': {'scope': {'location_id': 'icu'},
                            'rule': {'kind': 'allocation_preference', 'priority': 5}}}
    data = {**_data(), 'people': {'person': {}}, 'policies': [parent, child]}
    shift = _shift('icu') | {'id': 'shift', 'participants': []}
    result = _allocation_priority_explanations(data, [parent, child], shift=shift, pid='person')
    assert [item['priority'] for item in result['child-pref']] == [10, 5]
    assert sum(item['contribution'] for item in result['parent-pref']) == 15


def _allocation_policy(policy_id, scope, *, priority, strength='medium', **dates):
    return {
        'id': policy_id, 'name': policy_id, 'status': 'active', 'department_id': 'dept', **dates,
        'definition': {'scope': scope, 'strength': strength,
                       'rule': {'kind': 'allocation_preference', 'priority': priority}},
    }


def test_rule_explainer_priority_sum_uses_allocator_applicability_and_strength():
    from packages.domain.rule_explainer import _allocation_priority_explanations

    parent = _allocation_policy('parent-pref', {'location_id': 'hospital', 'service_ids': ['clinic-a']}, priority=10)
    child = _allocation_policy('child-pref', {'location_id': 'icu', 'service_ids': ['clinic-a']}, priority=5,
                               strength='high')
    data = {**_data(), 'people': {'person': {}}, 'policies': [parent, child],
            'generation_options': {'scoring': {'strengths': {'low': 1, 'medium': 3, 'high': 10, 'critical': 30}}}}
    shift = _shift('icu') | {'id': 'shift', 'participants': []}

    result = _allocation_priority_explanations(data, [parent, child], shift=shift, pid='person')

    assert [item['policy_id'] for item in result['parent-pref']] == ['parent-pref', 'child-pref']
    assert result['child-pref'][1]['strength'] == 'high'
    assert result['child-pref'][1]['contribution'] == 50 / 3
    assert sum(item['contribution'] for item in result['parent-pref']) == 10 + 50 / 3


@pytest.mark.parametrize('changes', [
    {'service_ids': ['clinic-b']},
    {'assignment_type_id': 'other-type'},
    {'person_ids': ['other-person']},
])
def test_rule_explainer_priority_sum_excludes_nonmatching_scope_dimensions(changes):
    from packages.domain.rule_explainer import _allocation_priority_explanations

    parent = _allocation_policy('parent-pref', {'location_id': 'hospital'}, priority=10)
    child_scope = {'location_id': 'icu', 'service_ids': ['clinic-a']}
    child_scope.update({key: value for key, value in changes.items() if key in {'service_ids', 'person_ids'}})
    child = _allocation_policy('child-pref', child_scope, priority=5)
    if 'assignment_type_id' in changes:
        child['definition']['scope']['assignment_type_id'] = changes['assignment_type_id']
    data = {**_data(), 'people': {'person': {}}, 'policies': [parent, child]}
    shift = _shift('icu') | {'id': 'shift', 'participants': []}

    assert _allocation_priority_explanations(data, [parent, child], shift=shift, pid='person') == {}


def test_rule_explainer_priority_sum_excludes_nonmatching_dates():
    from packages.domain.rule_explainer import _allocation_priority_explanations

    parent = _allocation_policy('parent-pref', {'location_id': 'hospital'}, priority=10)
    child = _allocation_policy('child-pref', {'location_id': 'icu'}, priority=5, starts_on='2026-01-02')
    data = {**_data(), 'people': {'person': {}}, 'policies': [parent, child]}
    shift = _shift('icu') | {'id': 'shift', 'participants': []}

    assert _allocation_priority_explanations(data, [parent, child], shift=shift, pid='person') == {}
