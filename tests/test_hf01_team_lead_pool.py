"""Regression coverage for HF-01 staffing-pool parity."""
from datetime import datetime, timezone

from packages.domain import leadership


A = datetime(2026, 10, 5, 8, tzinfo=timezone.utc)
B = datetime(2026, 10, 5, 12, tzinfo=timezone.utc)


def _data():
    return {
        'organisation': {'timezone': 'UTC'},
        'people': {'p1': {}, 'p2': {}, 'p3': {}},
        'eligibilities': [
            {'person_id': 'p1', 'service_id': 'clinic', 'starts_on': '2020-01-01'},
            {'person_id': 'p2', 'service_id': 'clinic', 'starts_on': '2020-01-01'},
        ],
        'types': {},
    }


def test_catalogue_pool_requires_dated_service_eligibility_and_tier_union():
    data = _data()
    scope = {'conditions': [{'field': 'service_ids', 'values': ['clinic']}]}
    line = {'settings': {'team_lead_requirement': {'selection_order': [
        {'conditions': [{'field': 'person_ids', 'values': ['p1']}]},
        {'conditions': [{'field': 'person_ids', 'values': ['p2']}]},
    ]}}}
    assert leadership.catalogue_staffing_pool(
        data, {'p1', 'p2', 'p3'}, scope, A, B, line=line) == {'p1', 'p2'}


def test_catalogue_pool_rejects_people_without_service_eligibility():
    data = _data()
    scope = {'conditions': [{'field': 'service_ids', 'values': ['missing-clinic']}]}
    assert leadership.catalogue_staffing_pool(data, {'p1', 'p2'}, scope, A, B) == set()


def test_ordered_candidate_pool_is_the_union_of_solver_tiers(monkeypatch):
    groups = {
        'first': ({'p1'}, set()),
        'second': (set(), {'p2'}),
    }

    def candidate_groups(_data, _shift, requirement, _candidates, _a, _b,
                         *, overlap_pairs=None):
        return list(groups[requirement['name']])

    monkeypatch.setattr(leadership, '_candidate_groups', candidate_groups)
    requirements = [
        {'name': 'first', 'selection_order': ({'conditions': []},)},
        {'name': 'second', 'selection_order': ({'conditions': []},)},
    ]
    assert leadership.ordered_candidate_pool(
        {}, {}, requirements, {'p1', 'p2'}, A, B) == {'p1', 'p2'}


def test_staffing_pool_breakdown_is_aggregate_and_privacy_safe():
    data = _data()
    scope = {'conditions': [{'field': 'service_ids', 'values': ['clinic']}]}
    breakdown = leadership.staffing_pool_breakdown(
        data, {'p1', 'p2', 'p3'}, scope, A, B,
        available={'p1'}, tier_people={'p1', 'p2'})
    assert breakdown == {
        'category': 3,
        'service_eligibility': 2,
        'duty_type': 2,
        'tier': 2,
        'availability': 1,
    }
