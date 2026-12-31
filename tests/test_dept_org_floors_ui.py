"""Department Rules' organisation-floor contract and quiet rendering guardrails."""
from datetime import date, timedelta
from pathlib import Path

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .governance_support import identity

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "apps/web/src"


def _floor(*, organisation_id: str, status: str, name: str, floor_id: str, proposer: str, approver: str,
           starts_on: date = date(2020, 1, 1), ends_on: date | None = None) -> m.OrganisationComplianceFloor:
    return m.OrganisationComplianceFloor(
        id=floor_id,
        organisation_id=organisation_id,
        name=name,
        kind="min_rest",
        status=status,
        revision=1,
        definition=s.PolicyDefinition.model_validate({
            "schema_version": 1, "scope": {}, "severity": "mandatory",
            "rule": {"kind": "min_rest", "hours": 11}, "overrides": [],
        }).model_dump(mode="json"),
        starts_on=starts_on,
        ends_on=ends_on,
        proposed_by=proposer,
        approved_by=approver if status in {"active", "retired"} else None,
    )


def test_department_reader_gets_only_active_org_floors_and_no_foreign_tenant(h):
    identity(h, "floor-coordinator", ["coordinator"])
    proposer = identity(h, "floor-proposer", ["admin", "installation_admin"])
    approver = identity(h, "floor-approver", ["admin", "installation_admin"])
    with transaction(h.app.state.engine, write=True) as db:
        foreign = m.Organisation(name="Synthetic foreign floor organisation", timezone="UTC")
        db.add(foreign)
        db.flush()
        today = m.now().date()
        rows = [
            _floor(organisation_id=h.seed["organisation_id"], status="active", name="Synthetic active floor", floor_id="active-floor", proposer=proposer, approver=approver),
            _floor(organisation_id=h.seed["organisation_id"], status="proposed", name="Synthetic proposed floor", floor_id="proposed-floor", proposer=proposer, approver=approver),
            _floor(organisation_id=h.seed["organisation_id"], status="retired", name="Synthetic retired floor", floor_id="retired-floor", proposer=proposer, approver=approver),
            _floor(organisation_id=h.seed["organisation_id"], status="active", name="Synthetic future floor", floor_id="future-floor", proposer=proposer, approver=approver, starts_on=today + timedelta(days=365)),
            _floor(organisation_id=h.seed["organisation_id"], status="active", name="Synthetic ended floor", floor_id="ended-floor", proposer=proposer, approver=approver, ends_on=date(2021, 1, 1)),
            _floor(organisation_id=foreign.id, status="active", name="Synthetic foreign floor", floor_id="foreign-floor", proposer=proposer, approver=approver),
        ]
        db.add_all(rows)

    client = h.client("floor-coordinator")
    response = client.get("/api/organisation/compliance-floors", headers={"origin": h.settings.public_origin})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["can_manage"] is False
    assert [row["id"] for row in payload["floors"]] == ["active-floor"]

    editor = h.client("floor-approver")
    response = editor.get("/api/organisation/compliance-floors", headers={"origin": h.settings.public_origin})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["can_manage"] is True
    assert {row["id"] for row in payload["floors"]} == {"active-floor", "proposed-floor", "retired-floor", "future-floor", "ended-floor"}
    assert "foreign-floor" not in {row["id"] for row in payload["floors"]}


def test_policies_applies_marks_org_floor_and_rota_adjustment_source_surfaces(h):
    from .test_rule_catalogue_api import approve, line, propose

    proposer = identity(h, "applies-floor-proposer", ["admin", "installation_admin"])
    approver = identity(h, "applies-floor-approver", ["admin", "installation_admin"])
    with transaction(h.app.state.engine, write=True) as db:
        db.add(_floor(
            organisation_id=h.seed["organisation_id"],
            status="active",
            name="Synthetic applies floor",
            floor_id="applies-active-floor",
            proposer=proposer,
            approver=approver,
        ))
    broad = line(numbers={"max": {"value": 1, "level": "mandatory"}}, measure="duties", period={"kind": "calendar_week"})
    policy = approve(h, propose(h, "workload_limit", [broad], catalogue_version=2)["record"])
    workspace = h.workspace()
    person_id = h.seed["people"][0]
    adjusted = h.command("coordinator", "workspace.rule_adjust", {
        "policy_id": policy["id"],
        "line_id": broad["id"],
        "number": "max",
        "person_id": person_id,
        "mode": "set",
        "amount": 2,
        "reason": "Synthetic rota adjustment for trace parity",
    }, workspace["id"], workspace["revision"])["workspace"]

    payload = h.get(
        "coordinator",
        f"/api/policies/applies?person_id={person_id}&day=2026-10-05&workspace_id={adjusted['id']}&include_trace=true",
    )
    rules_by_id = {row["policy_id"]: row for row in payload["rules"]}
    floor_traces = [row for row in payload["trace"] if row["policy_id"] == "applies-active-floor"]
    adjusted_traces = [row for row in payload["trace"] if row["policy_id"] == policy["id"] and row["status"] == "adjusted_by_rota"]
    assert rules_by_id["applies-active-floor"]["source_surface"] == "org_floor"
    assert floor_traces and all(row["source_surface"] == "org_floor" and row["status"] == "winning" for row in floor_traces)
    assert rules_by_id[policy["id"]]["source_surface"] == "rota_adjustment"
    assert adjusted_traces and all(row["source_surface"] == "rota_adjustment" for row in adjusted_traces)


def test_org_floor_view_is_quiet_without_floors_and_uses_shared_formatters_and_sorting():
    source = (WEB / "org_floors_view.ts").read_text(encoding="utf-8")
    assert "if(!floors.length)return;" in source
    assert "departmentToday()" in source
    assert "floor.status==='active'" in source and "floor.starts_on<=today" in source and "floor.ends_on>today" in source
    assert "event.preventDefault()" in source and "event.stopPropagation()" in source
    assert ".sort(byLabel)" in source
    assert "ruleSentence(rule,definition,namer(ctx).label,true)" in source
    assert "JSON.stringify" not in source
    assert "style=" not in source and ".style." not in source


def test_rules_trace_has_all_four_layer_badges_without_permission_literals():
    source = (WEB / "wb_rules_check.ts").read_text(encoding="utf-8")
    assert "badge('Org floor'" in source and "badge('Department'" in source
    assert "badge('Rota exception'" in source and "blueprintDriftBadge" in source
    assert "source_surface" in source
    assert "CAPABILITY." not in source
