"""Combined synthetic department E2E journey across quotas, rank/skill/programme
changes, composite/rotation grants, tiered team leads, and absence closures."""

from collections import Counter
from datetime import date

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.capacity_absence import UNAVAILABLE_STAFF
from tests.rota_strategies import uid
from tests.test_item6_capacity_slot_absence_closure import close
from tests.test_mandatory_order_lifecycle import generated
from tests.test_p0_quota_context_bounds_typeerror import block, line, quota
from tests.test_rule_catalogue_api import approve, propose

pytestmark = [pytest.mark.integration, pytest.mark.invariant(guards=(
    "packages/domain/",
    "packages/contracts/",
    "apps/api/main.py",
    "apps/api/commands.py",
    "apps/api/services/rule_catalogue.py",
    "apps/api/services/planning.py",
    "apps/api/services/generation",
    "apps/api/services/scheduling_facts.py",
    "apps/api/services/capacity_slot_closures.py",
    "apps/api/snapshots",
    "apps/worker/",
    "tests/conftest.py",
    "pyproject.toml",
    "requirements/",
))]

START, CHANGE, END = "2026-10-04", "2026-10-07", "2026-10-11"


def matching(**fields):
    return {
        "conditions": [
            {"field": key, "values": [value]} for key, value in fields.items()
        ]
    }


def promote_and_set_quotas(h, primary, backup, skill, programme):
    with transaction(h.app.state.engine) as db:
        member = db.scalars(
            select(m.Membership).where(m.Membership.person_id == primary)
        ).one()
        dept = member.department_id
        rank = db.scalars(select(m.Category).where(
            m.Category.department_id == dept, m.Category.id != member.category_id
        ).order_by(m.Category.id)).first()
        member.ends_on = date.fromisoformat(CHANGE)
        db.add(m.Membership(department_id=dept, person_id=primary, category_id=rank.id,
                            starts_on=member.ends_on))
        promoted = matching(person_ids=primary, category_ids=rank.id,
                            capability_ids=skill, programme_ids=programme)
        weekly = block(starts_on=START)
        bounded = block(repeat=False, starts_on=START, ends_on=END)
        minimum = {"min": (1, "mandatory")}
        stored = quota(
            line("regular", matching(person_ids=primary), weekly, minimum),
            line("promoted", promoted, weekly, minimum),
            line(
                "relief",
                matching(person_ids=backup),
                bounded,
                {"max": (1, "mandatory")},
            ),
        )
        db.add(m.Policy(
            department_id=dept, kind="catalogue", name="Synthetic placement workload",
            owner="Test", source="Test", starts_on=date.fromisoformat(START),
            definition=stored["definition"], status="active",
            created_by=h.seed["identities"]["coordinator"],
            approved_by=h.seed["identities"]["approver"],
        ))
        db.get(m.Organisation, h.seed["organisation_id"]).input_revision += 1


def department(h, primary, backup):
    def add(table, name, **fields):
        return h.configure(table, {
            "name": "Synthetic " + name, "starts_on": START, **fields,
        })["record"]["id"]

    first, second, placement = [
        add("services", code, short_code=code) for code in ("JTA", "JTB", "PLX")
    ]
    duty = add("assignment_types", "clinic", definition={
        "allow_shared_services": True, "shared_duty_reason": "Synthetic joint clinic",
        "requirements": [{"minimum": 1, "maximum": 1}],
    })
    for pid in (primary, backup):
        h.command("credentialer", "eligibility.create", {
            "person_id": pid, "service_id": first, "starts_on": START,
            "scope_service_ids": [first, second],
        })
    skill = add("capabilities", "placement lead")
    h.command("credentialer", "grant.create", {
        "person_id": primary, "capability_id": skill, "starts_on": CHANGE,
        "evidence": "Synthetic qualification",
    })
    programme = add("programmes", "training")
    cohort = add("cohorts", "intake", programme_id=programme, ends_on=END)
    kind = add("rotation_types", "placement")
    h.configure("rotation_type_service_grants", {
        "rotation_type_id": kind, "service_id": placement,
        "duty_type_ids": [duty], "duty_mode": "any",
    })
    dates = {"person_id": primary, "starts_on": CHANGE, "ends_on": END}
    h.configure("programme_memberships", {**dates, "programme_id": programme})
    h.configure("rotations", {
        **dates, "cohort_id": cohort, "rotation_type_id": kind, "service_id": first,
    })
    promote_and_set_quotas(h, primary, backup, skill, programme)
    lines = [{
        "id": uid(name),
        "where": matching(service_ids=service, assignment_type_ids=duty),
        "numbers": {"min": {"value": 1, "level": "mandatory"}},
        "settings": {"team_lead_requirement": {"selection_order": [
            matching(person_ids=primary), matching(person_ids=backup),
        ]}},
    } for name, service in (("joint", second), ("rotation", placement))]
    approve(h, propose(h, "team_leads", lines, catalogue_version=2)["record"])
    return duty, [first, second], [placement]


def _quota_summary(report):
    return {
        (row["person_id"], row["line_id"]): (
            row["comparison"], row["amount"], row["actual"], row["status"],
        )
        for row in report["rows"]
    }


def test_combined_department_journey(cp_sat_engine):
    h = cp_sat_engine
    primary, backup = h.seed["people"][:2]
    duty, joint, rotation = department(h, primary, backup)

    leave = h.command("coordinator", "availability.record", {
        "person_id": primary, "kind": "recorded_leave", "leave_type": "Annual leave",
        "start": "2026-10-06T08:00:00+02:00", "end": "2026-10-06T12:00:00+02:00",
        "private_reason": "Synthetic leave",
    })["record"]
    assert leave["kind"] == "recorded_leave"
    assert leave["person_id"] == primary

    catalogue = h.get("coordinator", f"/api/rules/catalogue?day={CHANGE}")
    leads = next(entry for entry in catalogue["entries"] if entry["id"] == "team_leads")
    assert leads["reach"] == {uid("joint"): 2, uid("rotation"): 1}
    assert leads["warnings"] == []

    draft = h.workspace("Synthetic joint clinics", START, END)
    assert draft["status"] == "draft"
    shift_ids = {}
    for day, services in ((5, joint), (6, joint), (8, rotation)):
        made = h.command("coordinator", "shift.create", {
            "workspace_id": draft["id"], "assignment_type_id": duty,
            "location_id": h.seed["locations"][0], "service_ids": services,
            "start": f"2026-10-{day:02}T08:00:00+02:00",
            "end": f"2026-10-{day:02}T12:00:00+02:00", "participants": [],
            "override_reason": "Synthetic empty session",
        }, revision=draft["revision"])
        draft = made["workspace"]
        shift_ids[day] = made["shift_id"]

    away_shift = next(s for s in h.detail(draft)["shifts"] if s["id"] == shift_ids[6])
    closure = close(h, away_shift, primary, source_leave_id=leave["id"])
    assert closure["shift_id"] == shift_ids[6]
    assert closure["person_id"] == primary
    assert closure["closure_scope"] == "person_capacity"
    assert closure["source_leave_id"] == leave["id"]
    assert closure["status"] == "active"

    draft = h.detail(draft)["workspace"]
    empty_snapshot = h.snapshot(draft)
    empty_away = next(s for s in empty_snapshot["shifts"] if s["id"] == shift_ids[6])
    assert empty_away["capacity_slot_closures"][0]["source_leave_id"] == leave["id"]
    assert empty_away["capacity_absence"]["state"] == UNAVAILABLE_STAFF
    assert not empty_away["capacity_absence"]["closed_session"]

    pre_validation = h.command(
        "coordinator", "workspace.validate",
        {"reason": "Synthetic pre-generation review"},
        draft["id"], draft["revision"],
    )["validation"]
    pre_counts = Counter(
        (finding["code"], finding["severity"])
        for finding in pre_validation["findings"]
    )
    assert pre_counts[("COVERAGE_GAP", "error")] == 3
    assert pre_counts[("LEAD_GAP", "error")] == 3
    assert pre_counts[("QUOTA_BELOW_MINIMUM", "error")] >= 1

    quotas_url = f"/api/workspaces/{draft['id']}/quotas?format=json"
    pre_quotas = h.get("coordinator", quotas_url)
    assert pre_quotas["complete"] is True
    assert _quota_summary(pre_quotas) == {
        (primary, uid("regular")): ("minimum", 1.0, 0, "below_minimum"),
        (primary, uid("promoted")): ("minimum", 1.0, 0, "below_minimum"),
        (backup, uid("relief")): ("maximum", 1.0, 0, "met"),
    }

    draft = h.detail(draft)["workspace"]
    job = generated(h, draft)
    assert job["status"] == "succeeded", job
    assert job["result"]["solver_status"] in {"OPTIMAL", "FEASIBLE"}
    assert job["result"]["status"] == "candidate_feasible"

    draft = h.command("coordinator", "generation.apply", {
        "workspace_id": draft["id"],
        "job_id": job["id"],
        "reason": "Synthetic placements",
    }, revision=draft["revision"])["workspace"]

    filled_snapshot = h.snapshot(draft)
    shifts_by_id = {shift["id"]: shift for shift in filled_snapshot["shifts"]}
    expected_leads = {5: primary, 6: backup, 8: primary}
    for day, expected_person in expected_leads.items():
        participants = shifts_by_id[shift_ids[day]]["participants"]
        actual = [(p["person_id"], p["team_lead"], p["source"]) for p in participants]
        assert actual == [(expected_person, True, "auto_schedule")]
    filled_away = shifts_by_id[shift_ids[6]]
    assert filled_away["capacity_slot_closures"][0]["person_id"] == primary
    assert filled_away["capacity_slot_closures"][0]["source_leave_id"] == leave["id"]
    assert filled_away["capacity_absence"]["state"] == UNAVAILABLE_STAFF
    assert not filled_away["capacity_absence"]["closed_session"]

    post_validation = h.command(
        "coordinator", "workspace.validate",
        {"reason": "Synthetic post-apply review"},
        draft["id"], draft["revision"],
    )["validation"]
    assert post_validation["findings"] == []

    post_quotas = h.get("coordinator", quotas_url)
    assert post_quotas["complete"] is True
    assert _quota_summary(post_quotas) == {
        (primary, uid("regular")): ("minimum", 1.0, 1, "met"),
        (primary, uid("promoted")): ("minimum", 1.0, 1, "met"),
        (backup, uid("relief")): ("maximum", 1.0, 1, "met"),
    }
