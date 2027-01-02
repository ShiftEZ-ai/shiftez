"""HF-09 regression coverage for rotation-scoped clinical authorization."""
from copy import deepcopy
from datetime import datetime

import pytest

from packages.domain.candidate_evidence import candidate_evidence, direct_coverage_shortages
from packages.domain.conditions import conditions_match
from packages.domain.validation import (
    QualifiedPeople, has_eligibility_for_shift, qualification_failures, record_completeness_issues,
)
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
    snapshot["programme_memberships"][0]["department_id"] = None
    assert not has_eligibility_for_shift(snapshot, "person", overtime, definition, a, b)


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


def _placement():
    snapshot, duties = _scenario()
    snapshot["people"]["person"]["tag_ids"] = ["group"]
    snapshot["rotation_types"] = {"rotation-a": {"department_id": "d", "active": True}}
    snapshot["cohorts"] = {"intake": {"programme_id": "one", "department_id": "d",
                                    "starts_on": "2026-01-01", "ends_on": "2027-01-01"}}
    snapshot["programmes"] = {pid: {"department_id": "d", "active": True} for pid in ("one", "two")}
    snapshot["programme_memberships"] = [
        {"id": pid, "programme_id": pid, "department_id": "d", "person_id": "person", "starts_on": "2026-01-01"}
        for pid in ("one", "two")]
    for rotation in snapshot["rotations"]:
        rotation["cohort_id"] = "intake"
    snapshot["rotation_type_service_grants"][0]["programme_id"] = "one"
    return snapshot, duties[0]


@pytest.mark.parametrize("change", ["other_programme", "withdrawn", "other_department", "expired_cohort",
                                    "inactive_programme", "inactive_type", "missing_cohort"])
def test_only_the_current_placement_can_authorise_a_service(change):
    snapshot, duty = _placement()
    definition = duty["type_snapshot"]["definition"]
    a, b = _window(duty)
    assert QualifiedPeople(snapshot)(duty, definition, a, b) == {"person"}
    if change == "other_programme":
        snapshot["cohorts"]["intake"]["programme_id"] = "two"
    elif change == "withdrawn":
        snapshot["programme_memberships"][0]["withdrawn"] = True
    elif change == "other_department":
        snapshot["rotations"][0]["department_id"] = "elsewhere"
    elif change == "expired_cohort":
        snapshot["cohorts"]["intake"]["ends_on"] = "2026-10-01"
    elif change == "inactive_programme":
        snapshot["programmes"]["one"]["active"] = False
    elif change == "inactive_type":
        snapshot["rotation_types"]["rotation-a"]["active"] = False
    else:
        snapshot["cohorts"].clear()
    assert not has_eligibility_for_shift(snapshot, "person", duty, definition, a, b)
    assert QualifiedPeople(snapshot)(duty, definition, a, b) == set()
    assert [item["code"] for item in candidate_evidence(snapshot, "person", duty)["exclusions"]] == ["ELIGIBILITY_MISSING"]


def test_dated_rotation_grants_match_person_conditions_without_creating_credentials():
    snapshot, duty = _placement()
    snapshot["capabilities"] = {"skill": {"active": True}}
    snapshot["grants"] = [{"person_id": "person", "department_id": "d", "capability_id": "skill", "service_id": None}]
    tree = {"match": "all", "conditions": [{"field": field, "values": [value]} for field, value in (
        ("tags", "group"), ("category_ids", "rank"), ("programme_ids", "one"), ("cohort_ids", "intake"),
        ("rotation_type_ids", "rotation-a"), ("capability_ids", "skill"), ("eligible_service_ids", "service-a"))]}
    before = deepcopy(snapshot)
    for context in (None, duty):
        assert conditions_match(snapshot, tree, "person", context, *_window(duty))
        assert not conditions_match(snapshot, tree, "person", context, *_window(snapshot["shifts"][1]))
    assert snapshot == before


@pytest.mark.parametrize("table,ident", [("cohorts", "intake"), ("rotation_types", "rotation-a")])
@pytest.mark.parametrize("live", [False, True])
def test_completeness_keeps_grant_definition_boundaries_in_either_order(table, ident, live):
    snapshot, duty = _placement()
    if live:
        snapshot["_duty_" + table] = deepcopy(snapshot[table])
        table = "_duty_" + table
    snapshot[table][ident]["starts_on"] = "2026-10-02"
    second = {**shift("second", 2, []), "service_ids": duty["service_ids"]}
    for pair in ([duty, second], [second, duty]):
        people = QualifiedPeople(snapshot)
        for row in pair:
            expected = {"person"} if row is second else set()
            assert people(row, row["type_snapshot"]["definition"], *_window(row)) == expected
        [issue] = record_completeness_issues(snapshot, pair)
        assert (issue["code"], issue["service_id"], issue["sample_person_ids"]) == (
            "ELIGIBILITY_MISSING", "service-a", ["person"])
    assert record_completeness_issues(snapshot, [second]) == []


def test_approved_absence_still_proves_shortage_during_authorised_rotation():
    snapshot, duty = _placement()
    snapshot.update(shifts=[duty], focus_ids=[duty["id"]], grants=[], fingerprint="test")
    snapshot["workspace"]["id"] = "draft"
    duty.update(locked=False, type_revision=1)
    duty["type_snapshot"]["definition"]["requirements"][0].update(from_minute=0, capabilities=[])
    assert direct_coverage_shortages(snapshot, [], {duty["id"]}) == []
    snapshot["availability"] = [{"id": "leave", "kind": "approved_leave", "person_id": "person",
                                 "start": duty["start"], "end": duty["end"]}]
    [gap] = direct_coverage_shortages(snapshot, [], {duty["id"]})
    assert (gap["code"], gap["required"], gap["available_upper_bound"]) == (
        "INSUFFICIENT_WHOLE_DUTY_CANDIDATES", 1, 0)
    assert [reason["code"] for reason in gap["candidates"][0]["exclusions"]] == ["UNAVAILABLE"]


def _dual_enrolment():
    from tests.rota_strategies import CLINIC, DEPARTMENT, snapshot, uid

    view = snapshot({"first": "2027-06-14", "zone": "UTC", "people": 1,
                     "duties": [[0, "day"], [1, "day"]], "cover": {"day": [1, 1]},
                     "placed": [], "leave": [], "rules": []})
    pid, kind = uid("p0"), uid("placement")
    view["eligibilities"] = []
    view["rotation_types"][kind] = {"id": kind, "department_id": DEPARTMENT, "name": "Placement"}
    for i, program in enumerate(("one", "two")):
        key = uid(program)
        view["programmes"][key] = {"id": key, "department_id": DEPARTMENT, "name": program, "active": True}
        view["programme_memberships"].append({"id": uid("member-" + program), "programme_id": key,
            "person_id": pid, "department_id": DEPARTMENT, "starts_on": "2027-06-01", "ends_on": "2027-07-01"})
        cohort = uid("intake-" + program)
        view["cohorts"][cohort] = {"id": cohort, "department_id": DEPARTMENT, "programme_id": key}
        view["rotations"].append({"id": uid("rotation-" + program), "rotation_type_id": kind, "cohort_id": cohort,
            "person_id": pid, "department_id": DEPARTMENT, "department_available": True,
            "starts_on": f"2027-06-{14+i}", "ends_on": f"2027-06-{15+i}"})
    view["rotation_type_service_grants"] = [{"id": uid("grant"), "department_id": DEPARTMENT,
        "rotation_type_id": kind, "programme_id": uid("one"), "service_id": CLINIC, "duty_mode": "any"}]
    return view


def test_readiness_reports_the_other_programmes_gap_in_both_duty_orders():
    from tests.rota_strategies import CLINIC, uid

    view = _dual_enrolment()
    covered, missing = view["shifts"]
    assert record_completeness_issues(view, [covered]) == []
    [issue] = record_completeness_issues(view, [missing])
    assert (issue["code"], issue["service_id"], issue["sample_person_ids"]) == (
        "ELIGIBILITY_MISSING", CLINIC, [uid("p0")])
    for order in ([covered, missing], [missing, covered]):
        assert record_completeness_issues(view, order) == [issue]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("overtime", [False, True])
def test_booked_mode_keeps_the_direct_grant_separate_from_the_other_programme(reverse, overtime):
    from packages.domain.validation import evaluate
    from tests.rota_strategies import CLINIC, uid, with_places

    view = with_places(_dual_enrolment(), {(uid("d0"), uid("p0")), (uid("d1"), uid("p0"))})
    view["eligibilities"] = [{"id": uid("direct"), "person_id": uid("p0"), "service_id": CLINIC,
                              "starts_on": "2027-06-15", "ends_on": "2027-06-16", "duty_mode": "regular"}]
    for duty in view["shifts"]:
        duty["participants"][0]["overtime"] = overtime
    if reverse:
        view["shifts"].reverse()
    failures = {row["shift_id"] for row in evaluate(view)["findings"] if row["code"] == "NOT_ELIGIBLE"}
    assert failures == ({uid("d1")} if overtime else set())


def test_scheduler_and_saved_checks_observe_the_placement_programme():
    from packages.domain import cp_sat, generation, input_manifest
    from tests.rota_strategies import uid

    view = _dual_enrolment()
    view["_duty_programmes"] = deepcopy(view["programmes"])
    view["_duty_programmes"][uid("one")]["active"] = False
    assert uid("one") in input_manifest.duty_authority_changes(view)["programmes"]
    assert not candidate_evidence(view, uid("p0"), view["shifts"][0])["eligible_and_available"]
    view["_duty_programmes"][uid("one")]["active"] = True
    for duty in view["shifts"]:
        duty["type_snapshot"]["definition"]["requirements"][0].update(minimum=0, target=1)
    for result in (cp_sat.generate(deepcopy(view), 5, 1, deterministic=True), generation.generate(deepcopy(view), 5)):
        assert {row["shift_id"] for row in result["additions"]} == {uid("d0")}


@pytest.mark.parametrize("change", [
    "empty_live_programmes", "missing_programmes", "wrong_programme_department", "wrong_type_department",
    "empty_types", "unlinked_cohort", "ambiguous_legacy", "missing_grant_department",
    "missing_type_department", "missing_programme_department", "missing_placement_department",
])
def test_missing_or_ambiguous_rotation_authority_never_substitutes_another_programme(change):
    snapshot, duty = _placement()
    if change == "empty_live_programmes":
        snapshot["_duty_programmes"] = {}
    elif change == "missing_programmes":
        del snapshot["programmes"]
    elif change == "wrong_programme_department":
        snapshot["programmes"]["one"]["department_id"] = "other"
    elif change == "wrong_type_department":
        snapshot["rotation_types"]["rotation-a"]["department_id"] = "other"
    elif change == "empty_types":
        snapshot["rotation_types"].clear()
    elif change == "missing_type_department":
        del snapshot["rotation_types"]["rotation-a"]["department_id"]
    elif change == "missing_programme_department":
        del snapshot["programmes"]["one"]["department_id"]
    elif change == "missing_placement_department":
        del snapshot["rotations"][0]["department_id"]
    elif change == "missing_grant_department":
        del snapshot["rotation_type_service_grants"][0]["department_id"]
    else:
        snapshot["rotations"][0].pop("cohort_id")
        snapshot["cohorts"].clear()
        snapshot["rotation_type_service_grants"][0]["programme_id"] = "two"
        if change == "ambiguous_legacy":
            for key in ("programmes", "cohorts", "rotation_types"):
                del snapshot[key]
    assert not has_eligibility_for_shift(snapshot, "person", duty, duty["type_snapshot"]["definition"], *_window(duty))
    tree = {"conditions": [{"field": "eligible_service_ids", "values": ["service-a"]}]}
    assert not conditions_match(snapshot, tree, "person", duty, *_window(duty))


@pytest.mark.parametrize("owner", [None, "other"])
def test_reduced_programme_membership_cannot_authorise_a_rotation_grant(owner):
    snapshot, duty = _placement()
    snapshot["programme_memberships"][0]["department_id"] = owner
    duty["required_programme_ids"] = ["one"]
    definition = duty["type_snapshot"]["definition"]

    def codes():
        return {row["code"] for row in qualification_failures(snapshot, "person", duty, definition, *_window(duty))}

    # A reduced membership can meet an ordinary programme requirement only.
    expected = set() if owner is None else {"PROGRAMME_MISSING"}
    assert codes() == expected | {"ELIGIBILITY_MISSING"}
    snapshot["eligibilities"] = [{"id": "direct", "person_id": "person", "service_id": "service-a"}]
    assert codes() == expected
    snapshot["programmes"]["one"]["ends_on"] = "2026-10-01"
    assert codes() == {"PROGRAMME_MISSING"}


def _captured_view(frozen, current):
    from types import SimpleNamespace

    from apps.api import models, workspace_baselines

    organisation = SimpleNamespace(**current["organisation"], input_revision=None, availability_revision=None)
    records = {models.Department: SimpleNamespace(organisation_id=organisation.id), models.Organisation: organisation}
    db = SimpleNamespace(get=lambda model, ident: records[model])
    workspace = SimpleNamespace(**current["workspace"])
    return workspace_baselines.live_safety_inputs(db, workspace, frozen, current=current, policies_captured=False)


def test_published_grant_uses_checked_placement_without_copying_tags_into_duty_authority():
    from apps.api.publication_rules import bind_checked_lists
    from tests.rota_strategies import uid

    view = _dual_enrolment()
    intake, person = uid("intake-one"), uid("p0")
    checked = deepcopy(view["cohorts"])
    checked[intake]["programme_id"] = uid("two")
    lists = {"cohorts": checked, "tags": {uid("tag"): {"name": "Checked group"}}}
    duty = view["shifts"][0]
    assert candidate_evidence(view, person, duty)["eligible_and_available"]
    bind_checked_lists(view, {"lists": lists, "moved": {}}, operational=False)
    assert not candidate_evidence(view, person, duty)["eligible_and_available"]
    assert view["cohorts"][intake]["programme_id"] == uid("one")
    assert "_duty_tags" not in view


@pytest.mark.parametrize("change", ["reassigned", "disabled", "removed_cohort", "removed_type"])
def test_captured_grant_tracks_live_placement_and_invalidates_saved_authority(change):
    from packages.contracts.schemas import GenerationOptions
    from packages.domain import input_manifest, solver_resume
    from tests.rota_strategies import uid

    frozen = _dual_enrolment()
    kind, intake = uid("placement"), uid("intake-one")
    frozen["rotation_types"][kind]["leave_policy"] = "not_allowed"
    current = deepcopy(frozen)
    original = _captured_view(frozen, current)
    current = deepcopy(frozen)
    if change == "reassigned":
        current["cohorts"][intake]["programme_id"] = uid("two")
    elif change == "disabled":
        current["rotation_types"][kind]["active"] = False
    elif change == "removed_cohort":
        del current["cohorts"][intake]
    else:
        del current["rotation_types"][kind]
    changed = _captured_view(frozen, current)
    duty = frozen["shifts"][0]
    assert candidate_evidence(original, uid("p0"), duty)["eligible_and_available"]
    assert not candidate_evidence(changed, uid("p0"), duty)["eligible_and_available"]
    for key in ("cohorts", "rotation_types"):
        assert changed[key] == frozen[key]
    before, after = (input_manifest.manifest(view, include_review=True) for view in (original, changed))
    assert before["review_token"] != after["review_token"]
    assert before["token"] != after["token"]
    assert input_manifest.duty_authority_changes(original) != input_manifest.duty_authority_changes(changed)
    options = GenerationOptions()
    assert solver_resume.resume_key(original, options, False, False) != solver_resume.resume_key(
        changed, options, False, False)
