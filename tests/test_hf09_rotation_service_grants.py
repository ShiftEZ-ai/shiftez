"""HF-09 regression coverage for rotation-scoped clinical authorization."""
from copy import deepcopy
from datetime import datetime

from packages.domain.validation import QualifiedPeople, has_eligibility_for_shift, qualification_failures
from tests.test_schedule_score import data, shift


def _scenario():
    duties = [shift("week-1", 1, [], "t"), shift("week-2", 8, [], "t"), shift("week-3", 15, [], "t")]
    for duty, service in zip(duties, ("service-a", "service-b", "service-c"), strict=True):
        duty["service_ids"] = [service]
    snapshot = data(duties)
    snapshot["people"] = {"person": {"id": "person", "active": True}}
    snapshot["memberships"] = [{"id": "membership", "person_id": "person", "department_id": "d",
                                 "category_id": "rank", "starts_on": "2020-01-01", "ends_on": "2030-01-01"}]
    snapshot["rotations"] = [
        {"id": "rotation-a", "person_id": "person", "department_id": "d", "rotation_type_id": "rotation-a",
         "department_available": True, "starts_on": "2026-10-01", "ends_on": "2026-10-08"},
        {"id": "away", "person_id": "person", "department_id": "d", "rotation_type_id": "rotation-a",
         "department_available": False, "starts_on": "2026-10-08", "ends_on": "2026-10-15"},
        {"id": "rotation-b", "person_id": "person", "department_id": "d", "rotation_type_id": "rotation-b",
         "department_available": True, "starts_on": "2026-10-15", "ends_on": "2026-10-22"},
    ]
    snapshot["rotation_type_service_grants"] = [
        {"id": "grant-a", "department_id": "d", "rotation_type_id": "rotation-a", "service_id": "service-a",
         "duty_type_ids": [], "duty_mode": "any"},
        {"id": "grant-b", "department_id": "d", "rotation_type_id": "rotation-b", "service_id": "service-c",
         "duty_type_ids": [], "duty_mode": "any"},
    ]
    return snapshot, duties


def _window(duty):
    return datetime.fromisoformat(duty["start"]), datetime.fromisoformat(duty["end"])


def test_handoff_is_strict_and_blank_or_away_week_fails_closed():
    snapshot, duties = _scenario()
    definition = duties[0]["type_snapshot"]["definition"]
    for duty, expected in zip(duties, ("service-a", None, "service-c"), strict=True):
        a, b = _window(duty)
        assert has_eligibility_for_shift(snapshot, "person", duty, definition, a, b) is (expected is not None)
        if expected is None:
            assert any(f["code"] == "ELIGIBILITY_MISSING" and f["service_id"] == "service-b"
                       for f in qualification_failures(snapshot, "person", duty, definition, a, b))


def test_rotation_grants_feed_qualified_people_without_a_second_lookup():
    snapshot, duties = _scenario()
    people = QualifiedPeople(snapshot)
    definition = duties[0]["type_snapshot"]["definition"]
    a, b = _window(duties[0])
    assert people(duties[0], definition, a, b) == {"person"}
    a, b = _window(duties[1])
    assert people(duties[1], definition, a, b) == set()


def test_programme_scope_duty_type_and_mode_are_fail_closed():
    snapshot, duties = _scenario()
    snapshot["programme_memberships"] = [{"id": "pm", "person_id": "person", "department_id": "d",
                                           "programme_id": "programme", "starts_on": "2020-01-01", "ends_on": "2030-01-01"}]
    snapshot["rotation_type_service_grants"] = [{
        "id": "scoped", "department_id": "d", "rotation_type_id": "rotation-a", "programme_id": "programme",
        "service_id": "service-a", "duty_type_ids": ["t"], "duty_mode": "overtime"}]
    definition = duties[0]["type_snapshot"]["definition"]
    a, b = _window(duties[0])
    assert not has_eligibility_for_shift(snapshot, "person", duties[0], definition, a, b)
    overtime = {**duties[0], "overtime": True}
    assert has_eligibility_for_shift(snapshot, "person", overtime, definition, a, b)


def test_person_level_eligibility_remains_backward_compatible_and_snapshot_is_immutable():
    snapshot, duties = _scenario()
    snapshot["rotation_type_service_grants"] = []
    snapshot["eligibilities"] = [{"id": "person-grant", "person_id": "person", "service_id": "service-b",
                                   "starts_on": "2020-01-01", "ends_on": None}]
    before = deepcopy(snapshot)
    definition = duties[1]["type_snapshot"]["definition"]
    a, b = _window(duties[1])
    assert has_eligibility_for_shift(snapshot, "person", duties[1], definition, a, b)
    assert snapshot == before
