"""Department Rules' organisation-floor contract and quiet rendering guardrails."""
from datetime import date
from pathlib import Path

from apps.api import models as m
from apps.api.db import transaction
from .governance_support import identity

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "apps/web/src"


def _floor(*, organisation_id: str, status: str, name: str, floor_id: str) -> m.OrganisationComplianceFloor:
    return m.OrganisationComplianceFloor(
        id=floor_id,
        organisation_id=organisation_id,
        name=name,
        kind="min_rest",
        status=status,
        revision=1,
        definition={"schema_version": 1, "scope": {}, "severity": "mandatory",
                    "rule": {"kind": "min_rest", "hours": 11}, "overrides": []},
        starts_on=date(2020, 1, 1),
        ends_on=None,
        proposed_by="synthetic-proposer",
        approved_by="synthetic-approver" if status == "active" else None,
    )


def test_department_reader_gets_only_active_org_floors_and_no_foreign_tenant(h):
    identity(h, "floor-coordinator", ["coordinator"])
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all([
            _floor(organisation_id=h.seed["organisation_id"], status="active", name="Synthetic active floor", floor_id="active-floor"),
            _floor(organisation_id=h.seed["organisation_id"], status="proposed", name="Synthetic proposed floor", floor_id="proposed-floor"),
            _floor(organisation_id=h.seed["organisation_id"], status="retired", name="Synthetic retired floor", floor_id="retired-floor"),
        ])

    client = h.client("floor-coordinator")
    response = client.get("/api/organisation/compliance-floors", headers={"origin": h.settings.public_origin})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["can_manage"] is False
    assert [row["id"] for row in payload["floors"]] == ["active-floor"]


def test_org_floor_view_is_quiet_without_floors_and_uses_shared_formatters_and_sorting():
    source = (WEB / "org_floors_view.ts").read_text(encoding="utf-8")
    assert "if(!floors.length)return;" in source
    assert ".filter(floor=>floor.status==='active')" in source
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
