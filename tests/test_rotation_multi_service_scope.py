from copy import deepcopy
from datetime import date, datetime
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import _finish_record
from apps.api.services import timeline_commands, training
from packages.contracts.schemas import RotationBlock, RotationInput, TimelineRotationInput
from packages.domain.candidate_evidence import candidate_evidence
from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.generation import generate as greedy_generate
from packages.domain.validation import (
    _completeness_peers,
    qualification_evidence_state,
    qualification_failures,
    record_completeness_issues,
)
from tests.test_schedule_score import data, shift


def ident(number):
    return f"00000000-0000-0000-0000-{number:012d}"


def rotation(**changes):
    value = {
        "person_id": ident(1), "cohort_id": ident(2), "rotation_type_id": ident(3),
        "starts_on": date(2027, 1, 1), "ends_on": date(2027, 1, 8),
        **changes,
    }
    return RotationInput.model_validate(value)


def _setup_programme_cohort(h, person_ids=None, *, starts_on="2026-01-01", ends_on="2028-01-01"):
    programme = h.configure("programmes", {"name": "Synthetic scope programme", "starts_on": starts_on})["record"]
    cohort = h.configure(
        "cohorts",
        {"name": "Synthetic scope cohort", "programme_id": programme["id"],
         "starts_on": starts_on, "ends_on": ends_on},
    )["record"]
    for pid in person_ids or [h.seed["people"][0]]:
        h.configure(
            "programme_memberships",
            {"person_id": pid, "programme_id": programme["id"], "starts_on": starts_on, "ends_on": ends_on},
            role="coordinator",
        )
    rotation_type = h.configure(
        "rotation_types", {"name": "Synthetic scope rotation", "starts_on": starts_on}, role="coordinator",
    )["record"]
    return programme, cohort, rotation_type


def _extra_service(h, name="Synthetic third clinic", *, active=True):
    return h.configure(
        "services",
        {"name": name, "starts_on": "2020-01-01", "active": active},
        role="admin",
    )["record"]


def _foreign_service_id(h):
    with transaction(h.app.state.engine, write=True) as db:
        other_org = m.Organisation(name="Synthetic neighbour org", timezone="UTC")
        db.add(other_org)
        db.flush()
        other_dept = m.Department(organisation_id=other_org.id, name="Synthetic neighbour dept")
        db.add(other_dept)
        db.flush()
        other_svc = m.Service(
            department_id=other_dept.id, name="Synthetic neighbour clinic", starts_on=date(2020, 1, 1),
        )
        db.add(other_svc)
        db.flush()
        return other_svc.id


def test_legacy_service_id_projects_to_one_included_service():
    saved = rotation(service_id=ident(4))
    assert saved.include_service_ids == [ident(4)]


def test_multi_service_scope_keeps_include_and_exclude_ids():
    saved = rotation(include_service_ids=[ident(4), ident(5)], exclude_service_ids=[ident(6)])
    assert saved.service_id is None
    assert saved.include_service_ids == [ident(4), ident(5)]
    assert saved.exclude_service_ids == [ident(6)]


@pytest.mark.parametrize("schema", [RotationInput, RotationBlock])
def test_scope_rejects_overlap(schema):
    value = {
        "include_service_ids": [ident(4)], "exclude_service_ids": [ident(4)],
        **({"person_id": ident(1), "cohort_id": ident(2), "starts_on": date(2027, 1, 1),
            "ends_on": date(2027, 1, 8)} if schema is RotationInput else {}),
    }
    with pytest.raises(ValidationError, match="both included and excluded"):
        schema.model_validate(value)


def test_rotation_value_reconciles_single_scope_edits_and_legacy_rows():
    source = SimpleNamespace(
        rotation_type_id=ident(3), person_id=ident(1), cohort_id=ident(2), service_id=ident(4),
        include_service_ids=[ident(4)], exclude_service_ids=[ident(6)], mentor_id=None,
        attachment_mentor_id=None, department_available=True, starts_on=date(2027, 1, 1),
        ends_on=date(2027, 8, 1),
    )
    changed_service = training._rotation_value(source, service_id=ident(5))
    assert changed_service.service_id == ident(5)
    assert changed_service.include_service_ids == [ident(5)]
    assert changed_service.exclude_service_ids == [ident(6)]

    changed_include = training._rotation_value(source, include_service_ids=[ident(4), ident(5)])
    assert changed_include.service_id is None
    assert changed_include.include_service_ids == [ident(4), ident(5)]


def test_timeline_prepare_reconciles_each_scope_field_and_preserves_on_move(monkeypatch):
    source = SimpleNamespace(
        id=ident(7), revision=3, rotation_type_id=ident(3), person_id=ident(1), cohort_id=ident(2),
        service_id=ident(4), include_service_ids=[ident(4)], exclude_service_ids=[ident(6)], mentor_id=None,
        attachment_mentor_id=None, department_available=True, starts_on=date(2027, 1, 1), ends_on=date(2027, 8, 1),
    )

    class Actor:
        person_id = ident(1)

        def permits(self, *roles):
            return True

    monkeypatch.setattr(timeline_commands, "scoped", lambda db, cls, row_id, actor: source)
    monkeypatch.setattr(timeline_commands, "person_access", lambda *args, **kwargs: None)
    monkeypatch.setattr(timeline_commands.catalogue, "programme_write_access", lambda *args, **kwargs: None)

    moved_dates = TimelineRotationInput(
        action="move", person_id=ident(1), rotation_id=source.id, expected_revision=3,
        starts_on=date(2027, 2, 1), reason="Synthetic move without scope change")
    assert "include_service_ids" not in moved_dates.model_fields_set
    [prepared], _, _ = timeline_commands._prepare(None, Actor(), moved_dates)
    assert prepared.service_id == ident(4)
    assert prepared.include_service_ids == [ident(4)]
    assert prepared.exclude_service_ids == [ident(6)]

    value = TimelineRotationInput(
        action="move", person_id=ident(1), rotation_id=source.id, expected_revision=3,
        starts_on=date(2027, 2, 1), service_id=ident(5), reason="Synthetic scope edit")
    [prepared], _, _ = timeline_commands._prepare(None, Actor(), value)
    assert prepared.service_id == ident(5) and prepared.include_service_ids == [ident(5)]

    value = TimelineRotationInput(
        action="move", person_id=ident(1), rotation_id=source.id, expected_revision=3,
        starts_on=date(2027, 2, 1), include_service_ids=[ident(4), ident(5)], reason="Synthetic scope edit")
    [prepared], _, _ = timeline_commands._prepare(None, Actor(), value)
    assert prepared.service_id is None and prepared.include_service_ids == [ident(4), ident(5)]


def test_timeline_template_action_allows_clean_input_and_rejects_scope_overrides():
    clean = TimelineRotationInput(
        action="template", person_id=ident(1), cohort_id=ident(2), template_id=ident(8),
        starts_on=date(2027, 1, 1), reason="Synthetic template placement",
    )
    assert clean.action == "template"
    for field in ("include_service_ids", "exclude_service_ids"):
        with pytest.raises(ValidationError, match="saved block definitions"):
            TimelineRotationInput(
                action="template", person_id=ident(1), cohort_id=ident(2), template_id=ident(8),
                starts_on=date(2027, 1, 1), reason="Synthetic template override",
                **{field: [ident(4)]},
            )


def test_bulk_snapshot_backfills_legacy_service_scope_without_row():
    service_id = ident(4)
    value = {"id": ident(9), "service_id": service_id, "include_service_ids": [], "exclude_service_ids": []}
    assert _finish_record("rotations", value) is value
    assert value["include_service_ids"] == [service_id]


def test_rotation_scope_is_shared_by_validator_and_candidate_evidence():
    session = shift("scope-duty", 4, [])
    session["service_ids"] = ["service-a"]
    snapshot = data([session])
    snapshot["eligibilities"] = [
        {"id": "elig-a", "person_id": "a", "service_id": "service-a", "starts_on": "2020-01-01", "ends_on": None},
        {"id": "elig-b", "person_id": "a", "service_id": "service-b", "starts_on": "2020-01-01", "ends_on": None},
        {"id": "elig-c", "person_id": "a", "service_id": "service-c", "starts_on": "2020-01-01", "ends_on": None},
    ]
    snapshot["rotations"] = [{
        "id": "rotation-a", "person_id": "a", "starts_on": "2026-10-01",
        "ends_on": "2026-11-01", "department_available": True,
        "include_service_ids": ["service-a"], "exclude_service_ids": ["service-b"],
    }]
    a, b = datetime.fromisoformat(session["start"]), datetime.fromisoformat(session["end"])
    definition = session["type_snapshot"]["definition"]
    assert qualification_failures(snapshot, "a", session, definition, a, b) == []
    assert candidate_evidence(snapshot, "a", session)["eligible_and_available"]

    outside = deepcopy(session)
    outside["service_ids"] = ["service-b"]
    excluded = qualification_failures(snapshot, "a", outside, definition, a, b)
    assert excluded[0]["code"] == "ELIGIBILITY_MISSING"
    assert excluded[0]["rotation_scope"] == "excluded"
    assert qualification_evidence_state(snapshot, "a", outside, excluded[0]) == "confirmed_ineligible"
    evidence = candidate_evidence(snapshot, "a", outside)
    assert evidence["exclusions"][0]["rotation_scope"] == "excluded"

    # Multi-service include scope (2+ services) acts as an allowlist for unincluded services.
    snapshot["rotations"][0]["include_service_ids"] = ["service-a", "service-c"]
    snapshot["rotations"][0]["exclude_service_ids"] = []
    not_included = qualification_failures(snapshot, "a", outside, definition, a, b)
    assert not_included[0]["code"] == "ELIGIBILITY_MISSING"
    assert not_included[0]["rotation_scope"] == "not_included"
    assert qualification_evidence_state(snapshot, "a", outside, not_included[0]) == "confirmed_ineligible"


def test_overnight_handover_across_rotation_boundary_does_not_lock_out():
    handover = shift("handover-duty", 4, [])
    handover["start"] = "2026-10-04T22:00:00+00:00"
    handover["end"] = "2026-10-05T06:00:00+00:00"
    handover["service_ids"] = ["service-a"]
    snapshot = data([handover])
    snapshot["eligibilities"] = [
        {"id": f"elig-{s}", "person_id": "a", "service_id": s, "starts_on": "2020-01-01", "ends_on": None}
        for s in ("service-a", "service-b", "service-c", "service-d")
    ]
    snapshot["rotations"] = [
        {"id": "rot-1", "person_id": "a", "starts_on": "2026-10-01", "ends_on": "2026-10-05",
         "department_available": True, "include_service_ids": ["service-a", "service-c"],
         "exclude_service_ids": ["service-b"]},
        {"id": "rot-2", "person_id": "a", "starts_on": "2026-10-05", "ends_on": "2026-11-01",
         "department_available": True, "include_service_ids": ["service-b", "service-d"],
         "exclude_service_ids": ["service-a"]},
    ]
    a, b = datetime.fromisoformat(handover["start"]), datetime.fromisoformat(handover["end"])
    definition = handover["type_snapshot"]["definition"]
    # Governed by rot-1 (in effect at 22:00 on Oct 4): service-a is allowed, service-b is excluded.
    assert qualification_failures(snapshot, "a", handover, definition, a, b) == []
    assert candidate_evidence(snapshot, "a", handover)["eligible_and_available"]

    handover_b = deepcopy(handover)
    handover_b["service_ids"] = ["service-b"]
    failures_b = qualification_failures(snapshot, "a", handover_b, definition, a, b)
    assert failures_b[0]["rotation_scope"] == "excluded"

    # A duty starting at midnight Oct 5 is governed by rot-2: service-b allowed, service-a excluded.
    next_shift = deepcopy(handover)
    next_shift["start"] = "2026-10-05T00:00:00+00:00"
    next_shift["end"] = "2026-10-05T08:00:00+00:00"
    next_a, next_b = datetime.fromisoformat(next_shift["start"]), datetime.fromisoformat(next_shift["end"])
    next_shift["service_ids"] = ["service-b"]
    assert qualification_failures(snapshot, "a", next_shift, definition, next_a, next_b) == []
    next_shift["service_ids"] = ["service-a"]
    assert qualification_failures(snapshot, "a", next_shift, definition, next_a, next_b)[0]["rotation_scope"] == "excluded"


def test_single_service_rotation_parity_and_completeness_boundaries(h):
    _, cohort, rotation_type = _setup_programme_cohort(h)
    person = h.seed["people"][0]
    svc0, svc1 = h.seed["services"][:2]
    rot = h.configure(
        "rotations",
        {"person_id": person, "cohort_id": cohort["id"], "rotation_type_id": rotation_type["id"],
         "service_id": svc0, "starts_on": "2026-10-05", "ends_on": "2026-10-10"},
        role="coordinator",
    )["record"]

    w = h.workspace("single service parity", "2026-10-04", "2026-10-11")
    w = h.shift(w, "2026-10-04T08:00:00+02:00", "2026-10-04T12:00:00+02:00", people=[], service=1, location=0)["workspace"]
    w = h.shift(w, "2026-10-06T08:00:00+02:00", "2026-10-06T12:00:00+02:00", people=[], service=1, location=0)["workspace"]
    snapshot = h.snapshot(w)
    snapshot["people"] = {person: snapshot["people"][person]}
    pre_shift, in_shift = sorted(snapshot["shifts"], key=lambda row: row["start"])

    # 1. Healthy legacy single-service rotation allows credentialed duties on other clinics everywhere.
    assert len(_completeness_peers(snapshot, snapshot["shifts"])) == 2
    assert record_completeness_issues(snapshot, snapshot["shifts"]) == []
    for item in snapshot["shifts"]:
        assert candidate_evidence(snapshot, person, item)["eligible_and_available"]
    for result in (cp_sat_generate(deepcopy(snapshot), 5, 1, deterministic=True),
                   greedy_generate(deepcopy(snapshot), 5)):
        assigned_ids = {row["shift_id"] for row in result["additions"]}
        assert assigned_ids == {pre_shift["id"], in_shift["id"]}, result

    # 2. Explicit exclusion blocks only the in-rotation shift and emits no false completeness issue.
    h.configure(
        "rotations",
        {"person_id": person, "cohort_id": cohort["id"], "rotation_type_id": rotation_type["id"],
         "include_service_ids": [svc0], "exclude_service_ids": [svc1],
         "starts_on": "2026-10-05", "ends_on": "2026-10-10"},
        rot["id"], rot["revision"], role="coordinator",
    )
    excluded_snapshot = h.snapshot(w)
    other_person = h.seed["people"][1]
    excluded_one = {**excluded_snapshot, "people": {person: excluded_snapshot["people"][person]}}
    assert len(_completeness_peers(excluded_one, excluded_one["shifts"])) == 2
    assert record_completeness_issues(excluded_one, excluded_one["shifts"]) == []
    assert candidate_evidence(excluded_one, person, pre_shift)["eligible_and_available"]
    in_ev = candidate_evidence(excluded_one, person, in_shift)
    assert not in_ev["eligible_and_available"]
    assert in_ev["exclusions"][0]["rotation_scope"] == "excluded"

    # With only the excluded trainee available, greedy places only pre_shift and CP-SAT refuses in_shift.
    greedy_one = greedy_generate(deepcopy(excluded_one), 5)
    assert {row["shift_id"] for row in greedy_one["additions"]} == {pre_shift["id"]}, greedy_one
    cp_one = cp_sat_generate(deepcopy(excluded_one), 5, 1, deterministic=True)
    assert not any(
        row["shift_id"] == in_shift["id"] and row["participant"]["person_id"] == person
        for row in cp_one["additions"]
    ), cp_one

    # With a second eligible clinician available, both CP-SAT and greedy cover in_shift without assigning person.
    excluded_two = {
        **excluded_snapshot,
        "people": {pid: excluded_snapshot["people"][pid] for pid in (person, other_person)},
    }
    for result in (cp_sat_generate(deepcopy(excluded_two), 5, 1, deterministic=True),
                   greedy_generate(deepcopy(excluded_two), 5)):
        by_shift = {row["shift_id"]: row["participant"]["person_id"] for row in result["additions"]}
        assert by_shift.get(in_shift["id"]) == other_person, result
        assert by_shift.get(pre_shift["id"]) in {person, other_person}, result


def test_catalogue_rotation_update_preserves_scope_and_rejects_overlap(h):
    _, cohort, rotation_type = _setup_programme_cohort(h)
    created = h.configure(
        "rotations",
        {"person_id": h.seed["people"][0], "cohort_id": cohort["id"], "rotation_type_id": rotation_type["id"],
         "include_service_ids": [h.seed["services"][0]], "exclude_service_ids": [h.seed["services"][1]],
         "starts_on": "2026-10-01", "ends_on": "2026-11-01"},
        role="coordinator",
    )["record"]
    partial = h.configure(
        "rotations",
        {"person_id": h.seed["people"][0], "cohort_id": cohort["id"], "rotation_type_id": rotation_type["id"],
         "starts_on": "2026-10-02", "ends_on": "2026-11-01"},
        created["id"], created["revision"], role="coordinator",
    )["record"]
    assert partial["include_service_ids"] == [h.seed["services"][0]]
    assert partial["exclude_service_ids"] == [h.seed["services"][1]]
    h.configure(
        "rotations",
        {"person_id": h.seed["people"][0], "cohort_id": cohort["id"], "rotation_type_id": rotation_type["id"],
         "exclude_service_ids": [h.seed["services"][0]],
         "starts_on": partial["starts_on"], "ends_on": partial["ends_on"]},
        partial["id"], partial["revision"], role="coordinator", status=422,
    )


def test_cross_tenant_service_ids_rejected_with_404_across_rotations_templates_and_plan(h):
    _, cohort, rotation_type = _setup_programme_cohort(h)
    foreign_svc = _foreign_service_id(h)
    person = h.seed["people"][0]

    # 1. rotations create rejects foreign service in include_service_ids and exclude_service_ids.
    for field in ("include_service_ids", "exclude_service_ids"):
        h.configure(
            "rotations",
            {"person_id": person, "cohort_id": cohort["id"], "rotation_type_id": rotation_type["id"],
             field: [foreign_svc], "starts_on": "2026-10-01", "ends_on": "2026-11-01"},
            role="coordinator", status=404,
        )

    # 2. rotation_templates create rejects foreign service in block include/exclude.
    for field in ("include_service_ids", "exclude_service_ids"):
        h.configure(
            "rotation_templates",
            {"name": f"Foreign {field} template", "blocks": [
                {"rotation_type_id": rotation_type["id"], field: [foreign_svc], "length": 4, "unit": "weeks"},
            ]},
            role="coordinator", status=404,
        )

    # 3. rotation.plan rejects foreign include/exclude even when every block would be skipped due to overlap.
    h.configure(
        "rotations",
        {"person_id": person, "cohort_id": cohort["id"], "rotation_type_id": rotation_type["id"],
         "starts_on": "2026-10-01", "ends_on": "2026-11-01"},
        role="coordinator",
    )
    for field in ("include_service_ids", "exclude_service_ids"):
        h.command(
            "coordinator", "rotation.plan",
            {"cohort_id": cohort["id"], "person_ids": [person], "starts_on": "2026-10-01",
             "blocks": [{"rotation_type_id": rotation_type["id"], field: [foreign_svc], "length": 4, "unit": "weeks"}],
             "reason": "Synthetic cross-tenant plan check"},
            status=404,
        )


def test_pre_upgrade_rotation_change_apply_and_undo(h):
    _, cohort, rotation_type = _setup_programme_cohort(h)
    person = h.seed["people"][0]
    svc0, svc1 = h.seed["services"][:2]
    created = h.configure(
        "rotations",
        {"person_id": person, "cohort_id": cohort["id"], "rotation_type_id": rotation_type["id"],
         "service_id": svc0, "starts_on": "2026-10-01", "ends_on": "2026-11-01"},
        role="coordinator",
    )["record"]
    # Simulate a pre-upgrade submitted rotation_change request lacking include/exclude keys.
    with transaction(h.app.state.engine, write=True) as db:
        req = m.RequestRecord(
            department_id=h.seed["department_id"],
            created_by=h.seed["identities"]["staff"],
            person_id=person,
            kind="rotation_change",
            counts_as_unavailable=False,
            rotation_id=created["id"],
            start=datetime.fromisoformat("2026-10-01T00:00:00+00:00"),
            end=datetime.fromisoformat("2026-11-02T00:00:00+00:00"),
            private_reason="Pre-upgrade rotation change request",
            details={
                "rotation_revision": created["revision"],
                "before": {"rotation_type_id": rotation_type["id"], "service_id": svc0,
                           "starts_on": "2026-10-01", "ends_on": "2026-11-01"},
                "proposed": {"rotation_type_id": rotation_type["id"], "service_id": svc1,
                             "starts_on": "2026-10-01", "ends_on": "2026-11-02"},
            },
        )
        db.add(req)
        db.flush()
        req_id, req_rev = req.id, req.revision

    approved = h.command(
        "approver", "request.decide",
        {"decision": "approve", "reason": "Approve pre-upgrade change"}, req_id, req_rev,
    )["record"]
    [after_apply] = [r for r in h.get("coordinator", "/api/catalogues")["rotations"] if r["id"] == created["id"]]
    assert after_apply["service_id"] == svc1
    assert after_apply["include_service_ids"] == [svc1]
    assert after_apply["exclude_service_ids"] == []
    assert after_apply["ends_on"] == "2026-11-02"

    h.command(
        "approver", "request.undo",
        {"reason": "Undo pre-upgrade change"}, req_id, approved["revision"],
    )
    [after_undo] = [r for r in h.get("coordinator", "/api/catalogues")["rotations"] if r["id"] == created["id"]]
    assert after_undo["service_id"] == svc0
    assert after_undo["include_service_ids"] == [svc0]
    assert after_undo["exclude_service_ids"] == []
    assert after_undo["ends_on"] == "2026-11-01"


def test_copy_forward_preserves_include_and_exclude_service_scopes(h):
    _, cohort, rotation_type = _setup_programme_cohort(h)
    person = h.seed["people"][0]
    svc0, svc1 = h.seed["services"][:2]
    svc2 = _extra_service(h, "Synthetic excluded clinic")["id"]

    # Multi-service rotation with include/exclude + single-service rotation with exclusion.
    h.configure(
        "rotations",
        {"person_id": person, "cohort_id": cohort["id"], "rotation_type_id": rotation_type["id"],
         "include_service_ids": [svc0, svc1], "exclude_service_ids": [svc2],
         "starts_on": "2026-10-01", "ends_on": "2026-11-01"},
        role="coordinator",
    )
    h.configure(
        "rotations",
        {"person_id": person, "cohort_id": cohort["id"], "rotation_type_id": rotation_type["id"],
         "include_service_ids": [svc0], "exclude_service_ids": [svc2],
         "starts_on": "2026-11-01", "ends_on": "2026-12-01"},
        role="coordinator",
    )

    copied = h.command(
        "coordinator", "rotation.copy",
        {"starts_on": "2026-10-01", "ends_on": "2026-12-01", "months": 6,
         "cohort_id": cohort["id"], "person_ids": [person], "reason": "Synthetic copy forward scope"},
    )["created"]
    assert len(copied) == 2
    by_start = {row["starts_on"]: row for row in copied}
    assert by_start["2027-04-01"]["service_id"] is None
    assert by_start["2027-04-01"]["include_service_ids"] == [svc0, svc1]
    assert by_start["2027-04-01"]["exclude_service_ids"] == [svc2]
    assert by_start["2027-05-01"]["service_id"] == svc0
    assert by_start["2027-05-01"]["include_service_ids"] == [svc0]
    assert by_start["2027-05-01"]["exclude_service_ids"] == [svc2]


def test_bulk_single_field_rotation_scope_edits(h):
    _, cohort, rotation_type = _setup_programme_cohort(h)
    person = h.seed["people"][0]
    svc0, svc1 = h.seed["services"][:2]
    created = h.configure(
        "rotations",
        {"person_id": person, "cohort_id": cohort["id"], "rotation_type_id": rotation_type["id"],
         "service_id": svc0, "starts_on": "2026-10-01", "ends_on": "2026-11-01"},
        role="coordinator",
    )["record"]

    # Bulk-edit only service_id on a single-service rotation.
    h.command(
        "coordinator", "bulk.apply",
        {"item_kind": "catalogue.update", "common": {"catalogue": "rotations"},
         "items": [{"target_id": created["id"], "expected_revision": created["revision"],
                    "changes": [{"field": "service_id", "value": svc1}]}],
         "reason": "Synthetic bulk service_id edit"},
    )
    [updated1] = [r for r in h.get("coordinator", "/api/catalogues")["rotations"] if r["id"] == created["id"]]
    assert updated1["service_id"] == svc1
    assert updated1["include_service_ids"] == [svc1]

    # Bulk-edit only include_service_ids to multi-service.
    h.command(
        "coordinator", "bulk.apply",
        {"item_kind": "catalogue.update", "common": {"catalogue": "rotations"},
         "items": [{"target_id": updated1["id"], "expected_revision": updated1["revision"],
                    "changes": [{"field": "include_service_ids", "value": [svc0, svc1]}]}],
         "reason": "Synthetic bulk include_service_ids edit"},
    )
    [updated2] = [r for r in h.get("coordinator", "/api/catalogues")["rotations"] if r["id"] == created["id"]]
    assert updated2["service_id"] is None
    assert updated2["include_service_ids"] == [svc0, svc1]


def test_board_and_timeline_resolve_excluded_service_names(h):
    _, cohort, rotation_type = _setup_programme_cohort(h)
    person = h.seed["people"][0]
    svc0 = h.seed["services"][0]
    retired_excluded = _extra_service(h, "Retired excluded clinic", active=False)

    h.configure(
        "rotations",
        {"person_id": person, "cohort_id": cohort["id"], "rotation_type_id": rotation_type["id"],
         "include_service_ids": [svc0], "exclude_service_ids": [retired_excluded["id"]],
         "starts_on": "2026-10-01", "ends_on": "2026-11-01"},
        role="coordinator",
    )

    board = h.get("coordinator", "/api/rotation-board?start=2026-10-01&end=2026-11-01")
    assert board["names"]["services"][retired_excluded["id"]] == "Retired excluded clinic"

    timeline = h.get("coordinator", "/api/timeline?start=2026-10-01&end=2026-11-01&layers=rotation")
    assert timeline["names"]["services"][retired_excluded["id"]] == "Retired excluded clinic"
