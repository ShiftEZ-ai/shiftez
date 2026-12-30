from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from packages.contracts.schemas import (
    PolicyDefinition, RoleEquivalencePolicy, TeamLeadRequirement,
)
from packages.domain.cp_sat import _PrepareRoleIndex
from packages.domain.role_equivalence import role_equivalence_applies
from packages.domain.validation import is_trainee, qualification_failures


def ident(n):
    return f"00000000-0000-4000-8000-{n:012d}"


def snapshot(service_id=None, *, starts_on="2026-01-01", ends_on=None):
    person, source, target, duty, service, department, capability = map(
        ident, (1, 2, 3, 4, 5, 6, 7))
    shift = {"id": ident(8), "assignment_type_id": duty,
             "service_ids": [service_id or service],
             "start": "2026-02-01T09:00:00+00:00", "end": "2026-02-01T10:00:00+00:00"}
    row = {"source_evidence": {"category_ids": [source]}, "target_rank_id": target,
           "service_ids": [service],
           "starts_on": starts_on}
    if ends_on:
        row["ends_on"] = ends_on
    data = {
        "organisation": {"timezone": "UTC"},
        "types": {duty: {"department_id": department}},
        "people": {person: {"name": "Synthetic"}}, "categories": {
            source: {"starts_on": "2020-01-01"}, target: {"starts_on": "2020-01-01"}},
        "memberships": [{"id": ident(9), "person_id": person,
                         "department_id": department,
                         "category_id": source, "starts_on": "2020-01-01"}],
        "eligibilities": [{"id": ident(10), "person_id": person, "service_id": service,
                            "starts_on": "2020-01-01"}],
        "programme_memberships": [], "programmes": {},
        "policies": [{"id": ident(11), "department_id": department,
                      "status": "active", "active": True,
                      "definition": {"role_equivalence_policies": [row]}}],
    }
    return data, shift, person, source, target, service, duty


def interval():
    return (datetime(2026, 2, 1, 9, tzinfo=timezone.utc),
            datetime(2026, 2, 1, 10, tzinfo=timezone.utc))


def test_contract_requires_explicit_nonempty_service_scope():
    with pytest.raises(ValidationError):
        RoleEquivalencePolicy.model_validate({
            "source_evidence": {"category_ids": [ident(1)]},
            "target_rank_id": ident(2), "service_ids": [], "starts_on": "2026-01-01"})
    alias = RoleEquivalencePolicy.model_validate({
        "source": {"category_ids": [ident(1)]}, "target_rank_id": ident(2),
        "service_ids": [ident(3)], "starts_on": "2026-01-01"})
    assert alias.source_evidence.category_ids == [ident(1)]


def test_equivalence_is_limited_to_service_and_effective_dates():
    data, shift, person, _, target, service, _ = snapshot()
    a, b = interval()
    assert role_equivalence_applies(data, person, shift, target, a, b)
    shift["service_ids"] = [ident(99)]
    assert not role_equivalence_applies(data, person, shift, target, a, b)
    data, shift, person, _, target, _, _ = snapshot(starts_on="2026-03-01")
    assert not role_equivalence_applies(data, person, shift, target, a, b)


def test_equivalence_is_limited_to_duty_type_and_location_scope():
    data, shift, person, _, target, service, duty = snapshot()
    a, b = interval()
    row = data['policies'][0]['definition']['role_equivalence_policies'][0]
    row['duty_type_ids'] = [duty]
    row['location_ids'] = [ident(50)]
    data['locations'] = {
        ident(50): {'parent_id': ident(51)}, ident(51): {'parent_id': None}}
    shift['location_id'] = ident(50)
    assert role_equivalence_applies(data, person, shift, target, a, b)
    shift['assignment_type_id'] = ident(99)
    assert not role_equivalence_applies(data, person, shift, target, a, b)


def test_default_policy_serialization_keeps_existing_contract_shape():
    dumped = PolicyDefinition(
        rule=TeamLeadRequirement(kind='team_lead_requirement')).model_dump(mode='json')
    assert 'role_equivalence_policies' not in dumped


def test_cp_sat_role_index_uses_the_same_scoped_equivalence():
    data, shift, person, _, target, _, duty = snapshot()
    a, b = interval()
    index = _PrepareRoleIndex(data, [shift], {})
    supervision = {'capability_id': ident(70), 'trainee_category_ids': [target]}
    participant = {
        'person_id': person, 'shift_id': shift['id'], 'participation': 'staff'}
    assert index.is_trainee(supervision, participant, a, b, shift)
    shift['service_ids'] = [ident(99)]
    assert not index.is_trainee(supervision, participant, a, b, shift)


def test_validation_and_trainee_role_share_equivalence_boundary():
    data, shift, person, _, target, service, duty = snapshot()
    a, b = interval()
    definition = {"allowed_category_ids": [target]}
    assert qualification_failures(data, person, shift, definition, a, b) == []
    assert is_trainee(
        data, {"trainee_category_ids": [target]},
        {"person_id": person, "_shift": shift}, a, b)
    shift["service_ids"] = [ident(99)]
    assert any(row["code"] == "RANK_NOT_ALLOWED" for row in qualification_failures(
        data, person, shift, definition, a, b))
    assert not is_trainee(
        data, {"trainee_category_ids": [target]},
        {"person_id": person, "_shift": shift}, a, b)
