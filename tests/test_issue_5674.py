from typing import get_args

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

    parent = {'id': 'parent-pref', 'department_id': 'dept',
              'definition': {'scope': {'location_id': 'hospital'},
                             'rule': {'kind': 'allocation_preference', 'priority': 10}}}
    child = {'id': 'child-pref', 'department_id': 'dept',
             'definition': {'scope': {'location_id': 'icu'},
                            'rule': {'kind': 'allocation_preference', 'priority': 5}}}
    result = _allocation_priority_explanations(_data(), [parent, child])
    assert [item['priority'] for item in result['child-pref']] == [10, 5]
    assert sum(item['priority'] for item in result['parent-pref']) == 15
