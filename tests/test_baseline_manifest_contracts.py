"""Typed baseline manifest contracts and row-level API lifecycle coverage.

Covers:
- Strict Pydantic validation for BaselineDependency, WorkspaceBaselineManifest,
  WorkspaceBaselineDependenciesPage, BaselineRefreshPreview changes, and
  GenerationManifestSummary / JobResult.
- Role scoping (permitted team roles vs denied roles and cross-department isolation).
- Source/mode filtering (including captured vs captured_safety, live, safety_overlay,
  derived, and combined source_family + mode filters) and pagination boundaries.
- Legacy manifest state (baselines created before row-level manifests existed).
- Completed generation job manifest scoping across /api/jobs, /api/jobs/{id},
  /api/jobs/{id}?full=true, and /api/jobs/{id}/status.
- End-to-end draft-create -> department-change -> refresh decision -> use_all_defaults ->
  Undo -> Redo -> archive -> restore path with intact manifests at every step.
"""
from collections import Counter
from dataclasses import replace
from datetime import date, timedelta
import uuid

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from apps.api import baseline_manifest, models as m
from apps.api.db import retry_write, transaction
from apps.api.main import create_app
from apps.api.serialization import CANDIDATE_EVIDENCE_REF, CANDIDATE_EVIDENCE_VERSION, candidate_evidence_count
from apps.api.workspace_baselines import generation_result_manifest, latest as latest_baseline
from apps.worker import main as worker
from packages.contracts import schemas as s
from .api_reviewed_roles import TEAM
from .governance_support import identity
from .test_organisation_isolation import OTHER, tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401


def _uuid() -> str:
    return str(uuid.uuid4())


def _hash(char: str = "a") -> str:
    return char * 64


def test_baseline_manifest_and_refresh_contracts_validate_and_reject_invalid_shapes():
    dep = s.BaselineDependency.model_validate({
        "id": _uuid(),
        "source_family": "duties",
        "source": "duties",
        "row_id": _uuid(),
        "row_revision": 2,
        "mode": "captured",
        "field_scope": ["name", "definition"],
        "definition_history_id": None,
        "metadata": {"entity_kind": "types"},
    })
    assert dep.model_dump(mode="json")["metadata"] == {"entity_kind": "types"}

    with pytest.raises(ValidationError):
        s.BaselineDependency.model_validate({
            "source_family": "unknown_source",
            "mode": "captured",
        })
    with pytest.raises(ValidationError):
        s.BaselineDependency.model_validate({
            "source_family": "duties",
            "mode": "captured",
            "row_revision": 0,
        })
    with pytest.raises(ValidationError):
        s.BaselineDependency.model_validate({
            "source_family": "duties",
            "mode": "captured",
            "metadata": {"entity_kind": "types", "private_note": "must reject"},
        })

    manifest = s.WorkspaceBaselineManifest.model_validate({
        "id": _uuid(),
        "baseline_id": _uuid(),
        "workspace_id": _uuid(),
        "manifest_hash": _hash("b"),
        "dependency_count": 4,
        "captured_count": 2,
        "live_count": 1,
        "safety_overlay_count": 0,
        "derived_count": 1,
    })
    dumped_manifest = manifest.model_dump(mode="json")
    assert "dependencies" not in dumped_manifest

    with pytest.raises(ValidationError):
        s.WorkspaceBaselineManifest.model_validate({
            "baseline_id": _uuid(),
            "workspace_id": _uuid(),
            "manifest_hash": "not-a-sha256",
        })
    with pytest.raises(ValidationError):
        s.WorkspaceBaselineManifest.model_validate({
            "baseline_id": _uuid(),
            "workspace_id": _uuid(),
            "dependency_count": -1,
        })

    preview = s.BaselineRefreshPreview.model_validate({
        "workspace_id": _uuid(),
        "revision": 3,
        "comparison_hash": _hash("c"),
        "changes": [
            {
                "source": "rules",
                "status": "conflict",
                "snapshot_hash": _hash("1"),
                "department_hash": _hash("2"),
                "draft_hash": _hash("3"),
                "safety": True,
                "mandatory": True,
                "rule_changes": [{
                    "id": _uuid(),
                    "name": "Synthetic weekly limit",
                    "baseline": ["At most 4 duties"],
                    "department": ["At most 3 duties"],
                    "draft": ["At most 4 duties"],
                    "baseline_known": True,
                }],
            },
            {
                "source": "duties",
                "status": "department",
                "snapshot_hash": _hash("4"),
                "department_hash": _hash("5"),
                "draft_hash": _hash("4"),
                "safety": False,
                "mandatory": False,
                "keep_available": True,
                "catalogue_changes": [{
                    "catalogue": "assignment_types",
                    "key": "types",
                    "id": _uuid(),
                    "name": "Synthetic Day Shift",
                    "fields": [{
                        "field": "definition.default_timing.start_time",
                        "label": "Start time",
                        "baseline": "08:00",
                        "department": "09:00",
                        "draft": "08:00",
                        "baseline_known": True,
                        "both_limits": True,
                    }],
                }],
            },
            {
                "source": "score",
                "status": "department",
                "snapshot_hash": _hash("6"),
                "department_hash": _hash("7"),
                "draft_hash": _hash("6"),
                "safety": False,
                "mandatory": False,
                "decision_group": "generation_defaults",
                "settings_changes": [{
                    "field": "generation_defaults.scoring.wish_debt_cap",
                    "label": "Preference Debt Cap",
                    "baseline": 2,
                    "department": 5,
                    "draft": 2,
                    "baseline_known": True,
                }],
            },
        ],
        "unknown_sources": [],
        "unknown_omitted_sources": [],
        "conflicts": ["rules"],
        "ready": False,
        "manifest": dumped_manifest,
    })
    dumped_preview = preview.model_dump(mode="json")
    assert "settings_changes" not in dumped_preview["changes"][0]
    assert dumped_preview["changes"][1]["catalogue_changes"][0]["fields"][0]["both_limits"] is True
    assert dumped_preview["changes"][2]["decision_group"] == "generation_defaults"

    with pytest.raises(ValidationError):
        s.BaselineRefreshChange.model_validate({
            "source": "rules",
            "status": "unchanged",
            "snapshot_hash": _hash("1"),
            "department_hash": _hash("1"),
            "draft_hash": _hash("1"),
            "safety": False,
            "mandatory": False,
        })

    job_result = s.JobResult.model_validate({
        "status": "candidate_feasible",
        "solver_status": "OPTIMAL",
        "generation_manifest": {
            "format": 1,
            "baseline": {
                "id": manifest.baseline_id,
                "hash": _hash("d"),
                "snapshot_hash": _hash("d"),
                "schema_version": 1,
                "included_sources": ["people", "duties"],
                "manifest": dumped_manifest,
            },
            "sources": {"requested": ["people", "duties"], "included": ["people", "duties"], "omitted": []},
            "generation": {
                "engine": "cp_sat",
                "baseline_manifest_hash": manifest.manifest_hash,
                "baseline_dependency_count": 4,
                "baseline_dependency_counts": {
                    "captured": 2,
                    "live": 1,
                    "safety_overlay": 0,
                    "derived": 1,
                },
            },
        },
    })
    assert job_result.generation_manifest is not None
    assert job_result.generation_manifest.generation.baseline_dependency_count == 4

    with pytest.raises(ValidationError):
        s.GenerationBaselineManifestSummary.model_validate({
            "baseline_manifest_hash": "short",
            "baseline_dependency_count": 1,
            "baseline_dependency_counts": {"captured": 1, "live": 0, "safety_overlay": 0, "derived": 0},
        })


@pytest.mark.parametrize("extra", [{}, {"layout": "session_blocks"}, {"layout": "session_blocks", "added_later": 1}])
def test_job_contract_keeps_an_evidence_reference_with_keys_it_does_not_know(extra):
    """The worker owns this reference: a new key, such as its row layout, passes through every typed job result."""
    reference = {"version": CANDIDATE_EVIDENCE_VERSION, "count": 2, "digest": _hash("d"), **extra}
    assert candidate_evidence_count(reference) == 2
    stored = {"status": "candidate_feasible", CANDIDATE_EVIDENCE_REF: reference}
    result = {**stored, "generation_manifest": {"format": 1, "result": generation_result_manifest(stored)}}
    dumped = s.JobResult.model_validate(result).model_dump(mode="json")
    assert dumped[CANDIDATE_EVIDENCE_REF] == reference
    assert dumped["generation_manifest"]["result"][CANDIDATE_EVIDENCE_REF] == reference


def test_frontend_uses_generated_baseline_contracts_without_duplicate_schemas():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    draft_baseline = (root / "apps/web/src/draft_baseline.ts").read_text(encoding="utf-8")
    app = (root / "apps/web/src/app.ts").read_text(encoding="utf-8")
    generated = (root / "apps/web/src/generated.ts").read_text(encoding="utf-8")

    for name in (
        "BaselineDependencyMetadata",
        "BaselineDependency",
        "WorkspaceBaselineManifest",
        "WorkspaceBaselineDependenciesPage",
        "BaselineRuleChange",
        "BaselineRefreshFieldChange",
        "BaselineCatalogueChange",
        "BaselineRefreshChange",
        "BaselineRefreshPreview",
        "GenerationBaselineDependencyCounts",
        "GenerationBaselineManifestSummary",
        "GenerationManifestSummary",
    ):
        assert f"export type {name} =" in generated, name

    assert "BaselineRefreshChange" in draft_baseline
    assert "BaselineRefreshFieldChange" in draft_baseline
    assert "export type BaselineChange=BaselineRefreshChange;" in draft_baseline
    assert "export type BaselineField=BaselineRefreshFieldChange;" in draft_baseline
    assert "Omit<GeneratedBaselineRefreshPreview" not in app
    assert "BaselineRefreshPreview" in app


def test_baseline_dependencies_filters_pagination_and_role_access(h):
    # Ensure safety_overlay (scheduling fact) and captured_safety (mandatory rule) exist in the manifest.
    h.policy({"kind": "min_rest", "hours": 11}, severity="mandatory")
    for idx in range(6):
        h.configure("categories", {"name": f"Synthetic manifest rank {idx}", "starts_on": "2020-01-01"})
    draft = h.workspace("Synthetic filter and page draft")
    base = f"/api/workspaces/{draft['id']}/baseline/dependencies"

    # Denied roles cannot read baseline dependencies.
    for role in ("staff", "credentialer", "operator", "installation_admin"):
        if role not in h.seed["identities"]:
            identity(h, role, [role])
        assert h.client(role).get(base).status_code == 403, role

    # Permitted team roles receive validated pages.
    for role in sorted(TEAM):
        if role not in h.seed["identities"]:
            identity(h, role, [role])
        reply = h.client(role).get(base, params={"limit": 5, "offset": 0})
        assert reply.status_code == 200, (role, reply.text)
        page = s.WorkspaceBaselineDependenciesPage.model_validate(reply.json())
        assert page.manifest is not None
        assert page.total == page.manifest.dependency_count > 5
        assert len(page.items) == 5 and page.has_more

    # Full pagination with limit=4 yields every row exactly once without gaps or duplicates.
    collected, offset, first_manifest = [], 0, None
    while True:
        reply = h.client("coordinator").get(base, params={"limit": 4, "offset": offset})
        assert reply.status_code == 200
        page = s.WorkspaceBaselineDependenciesPage.model_validate(reply.json())
        if first_manifest is None:
            first_manifest = page.manifest
        else:
            assert page.manifest == first_manifest
        collected.extend(page.items)
        if not page.has_more:
            break
        offset += len(page.items)
    assert len(collected) == first_manifest.dependency_count
    keys = [(item.source_family, item.metadata.entity_kind, item.row_id) for item in collected]
    assert len(keys) == len(set(keys))

    # Query bounds are enforced cleanly.
    assert h.client("coordinator").get(base, params={"limit": 0}).status_code == 422
    assert h.client("coordinator").get(base, params={"limit": 501}).status_code == 422
    assert h.client("coordinator").get(base, params={"offset": -1}).status_code == 422

    # Combined source_family + mode filters narrow total while keeping manifest totals whole.
    duties_captured = s.WorkspaceBaselineDependenciesPage.model_validate(
        h.get("coordinator", f"{base}?source_family=duties&mode=captured&limit=500")
    )
    assert duties_captured.items
    assert all(item.source_family == "duties" and item.mode in {"captured", "captured_safety"}
               for item in duties_captured.items)
    assert duties_captured.total == len(duties_captured.items)
    assert duties_captured.manifest.dependency_count == len(collected)

    # Filtered pagination with limit=2 matches the full filtered set.
    paged_duties = []
    while True:
        chunk = s.WorkspaceBaselineDependenciesPage.model_validate(
            h.get("coordinator", f"{base}?source_family=duties&mode=captured&limit=2&offset={len(paged_duties)}")
        )
        paged_duties.extend(chunk.items)
        assert chunk.total == duties_captured.total
        if not chunk.has_more:
            break
    assert [item.id for item in paged_duties] == [item.id for item in duties_captured.items]

    # Mode filter distinguishes captured (captured + captured_safety) from captured_safety alone and derived.
    mode_counts = Counter(item.mode for item in collected)
    derived_page = s.WorkspaceBaselineDependenciesPage.model_validate(
        h.get("coordinator", f"{base}?source_family=derived&mode=derived&limit=500")
    )
    assert derived_page.total == mode_counts["derived"] > 0
    assert all(item.source_family == "derived" and item.mode == "derived" for item in derived_page.items)

    safety_captured = s.WorkspaceBaselineDependenciesPage.model_validate(
        h.get("coordinator", f"{base}?mode=captured_safety&limit=500")
    )
    assert safety_captured.total == mode_counts["captured_safety"]
    assert all(item.mode == "captured_safety" for item in safety_captured.items)


def test_completed_generation_job_scopes_manifest_and_validates_contract(tenants):  # noqa: F811
    h, owner, _other, sibling = tenants
    here, there = h.seed["department_id"], sibling["id"]
    with transaction(owner, write=True) as db:
        db.get(m.Organisation, h.seed["organisation_id"]).share_people_between_departments = False
        other_person = m.Person(organisation_id=h.seed["organisation_id"], display_name="Synthetic sibling scope person")
        db.add(other_person)
        db.flush()
        other_rank = m.Category(department_id=there, name="Synthetic sibling rank", starts_on=date(2020, 1, 1))
        db.add(other_rank)
        db.flush()
        db.add(m.Membership(department_id=there, person_id=other_person.id, category_id=other_rank.id,
                            starts_on=date(2020, 1, 1)))

    draft = h.shift(h.workspace("Synthetic completed run scoping"), people=[])["workspace"]
    job = h.command("coordinator", "job.create", {"workspace_id": draft["id"], "kind": "generation"},
                    revision=draft["revision"])["job"]
    while h.process_jobs():
        pass

    expected_manifest = s.WorkspaceBaselineDependenciesPage.model_validate(
        h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/dependencies?limit=500")
    ).manifest.model_dump(mode="json")

    with transaction(owner) as db:
        stored_job = db.get(m.Job, job["id"])
        stored_count = stored_job.input_snapshot["generation_manifest"]["generation"]["baseline_dependency_count"]
        assert stored_count > expected_manifest["dependency_count"]

    listed_jobs = h.get("coordinator", f"/api/jobs?workspace_id={draft['id']}")["jobs"]
    listed = next(row for row in listed_jobs if row["id"] == job["id"])
    detail = h.get("coordinator", f"/api/jobs/{job['id']}")["job"]
    detail_full = h.get("coordinator", f"/api/jobs/{job['id']}?full=true")["job"]
    status_row = h.get("coordinator", f"/api/jobs/{job['id']}/status")["job"]

    for view_name, row in (("list", listed), ("status", status_row), ("detail", detail), ("detail_full", detail_full)):
        assert row["status"] == "succeeded", view_name
        typed_result = s.JobResult.model_validate(row["result"])
        if view_name == "list":
            assert typed_result.generation_manifest is not None, view_name
        if typed_result.generation_manifest is not None:
            gm = row["result"]["generation_manifest"]
            assert gm["baseline"]["manifest"] == expected_manifest, view_name
            assert gm["generation"]["baseline_manifest_hash"] == expected_manifest["manifest_hash"], view_name
            assert gm["generation"]["baseline_dependency_count"] == expected_manifest["dependency_count"], view_name
            assert gm["generation"]["baseline_dependency_counts"] == {
                "captured": expected_manifest["captured_count"],
                "live": expected_manifest["live_count"],
                "safety_overlay": expected_manifest["safety_overlay_count"],
                "derived": expected_manifest["derived_count"],
            }, view_name
            assert gm["generation"]["baseline_dependency_count"] < stored_count, view_name


def test_worker_lease_recovery_retains_baseline_manifest_across_organisations(tenants):  # noqa: F811
    h, owner, other, _sibling = tenants
    other_role = f"{OTHER}coordinator"
    cp_sat_settings = replace(
        h.settings,
        generation_engine="cp_sat",
        worker_long_solve_slots=2,
        worker_cpu_cap=max(h.settings.worker_cpu_cap, 4),
    )
    h.settings = cp_sat_settings
    h.app = create_app(cp_sat_settings, engine=h.app.state.engine)
    h.clients.clear()
    base_worker = getattr(h, "worker_engine", h.app.state.engine)
    worker_engine = base_worker.execution_options(rota_write_settings=cp_sat_settings)

    draft_a = h.shift(h.workspace("Synthetic org A recovery"), people=[])["workspace"]
    job_a = h.command("coordinator", "job.create", {"workspace_id": draft_a["id"], "kind": "generation"},
                      revision=draft_a["revision"])["job"]

    draft_b = h.command(other_role, "workspace.create", {
        "name": "Synthetic org B recovery", "starts_on": draft_a["starts_on"], "ends_on": draft_a["ends_on"],
    })["workspace"]
    draft_b = h.command(other_role, "shift.create", {
        "workspace_id": draft_b["id"],
        "assignment_type_id": other["type"],
        "location_id": other["location"],
        "service_ids": [other["service"]],
        "start": "2026-10-04T08:00:00+02:00",
        "end": "2026-10-04T12:00:00+02:00",
        "participants": [],
        "attributes": {},
        "override_reason": "Synthetic org B recovery duty",
    }, revision=draft_b["revision"])["workspace"]
    job_b = h.command(other_role, "job.create", {"workspace_id": draft_b["id"], "kind": "generation"},
                      revision=draft_b["revision"])["job"]

    for _ in range(2):
        claim = worker.claim_pending(worker_engine, kinds={"generation"})
        assert claim is not None
        worker.prepare_deferred_generation(worker_engine, claim, cp_sat_settings)

    # Expire both running leases with staged terminal results across two organisations.
    expired_at = m.now() - timedelta(seconds=worker.JOB_LEASE_SECONDS + 60)
    with transaction(owner, write=True) as db:
        for job_id in (job_a["id"], job_b["id"]):
            row = db.get(m.Job, job_id)
            row.result = {**worker.needs_more_time(row), "stop_reason": "operator_stop"}
            row.heartbeat_at = expired_at

    # First pass settles org A under org A's RLS context and leaves org B for the next pass.
    assert worker.claim_pending(worker_engine, kinds={"generation"}) is None
    with transaction(owner) as db:
        row_a, row_b = db.get(m.Job, job_a["id"]), db.get(m.Job, job_b["id"])
        assert (row_a.status, row_a.error_code) == ("succeeded", None)
        assert (row_b.status, row_b.error_code) == ("running", None)

    # Second pass settles org B cleanly under org B's RLS context.
    assert worker.claim_pending(worker_engine, kinds={"generation"}) is None
    with transaction(owner) as db:
        row_b = db.get(m.Job, job_b["id"])
        assert (row_b.status, row_b.error_code) == ("succeeded", None)

    for role, draft, job in (("coordinator", draft_a, job_a), (other_role, draft_b, job_b)):
        expected_manifest = s.WorkspaceBaselineDependenciesPage.model_validate(
            h.get(role, f"/api/workspaces/{draft['id']}/baseline/dependencies?limit=500")
        ).manifest.model_dump(mode="json")
        listed = next(
            row for row in h.get(role, f"/api/jobs?workspace_id={draft['id']}")["jobs"]
            if row["id"] == job["id"]
        )
        assert listed["status"] == "succeeded"
        gm = listed["result"]["generation_manifest"]
        assert gm["baseline"]["manifest"] == expected_manifest
        assert gm["generation"]["baseline_manifest_hash"] == expected_manifest["manifest_hash"]
        assert gm["generation"]["baseline_dependency_count"] == expected_manifest["dependency_count"]
        assert gm["generation"]["baseline_dependency_counts"] == {
            "captured": expected_manifest["captured_count"],
            "live": expected_manifest["live_count"],
            "safety_overlay": expected_manifest["safety_overlay_count"],
            "derived": expected_manifest["derived_count"],
        }


def test_worker_launch_and_direct_finish_keep_the_baseline_manifest(tenants):  # noqa: F811
    """Row security hides an unbound worker's manifest rows, and the run's provenance would silently lose them."""
    h, owner, _other, _sibling = tenants
    worker_engine = getattr(h, "worker_engine", h.app.state.engine).execution_options(rota_write_settings=h.settings)
    draft = h.shift(h.workspace("Synthetic launch provenance"), people=[])["workspace"]
    job = h.command("coordinator", "job.create", {"workspace_id": draft["id"], "kind": "generation"},
                    revision=draft["revision"])["job"]

    def stored_manifest():
        with transaction(owner) as db:
            row = db.get(m.Job, job["id"])
            manifest = db.scalar(select(m.WorkspaceBaselineManifest).where(
                m.WorkspaceBaselineManifest.baseline_id == row.input_snapshot["baseline"]["id"]))
            return row.status, row.input_snapshot["generation_manifest"], manifest.manifest_hash, manifest.dependency_count

    claim = worker.claim_pending(worker_engine, kinds={"generation"})
    assert claim["id"] == job["id"]
    # The launch manifest is all that a run which later fails keeps.
    assert worker.prepare_deferred_generation(worker_engine, claim, h.settings)
    status, launch, manifest_hash, dependency_count = stored_manifest()
    assert status == "running" and dependency_count > 0
    assert launch["baseline"]["manifest"]["manifest_hash"] == manifest_hash
    assert launch["generation"]["baseline_dependency_count"] == dependency_count

    # Without a prepared finish, the writer itself verifies the baseline and builds the final manifest.
    with transaction(owner) as db:
        result = {**worker.needs_more_time(db.get(m.Job, job["id"])), "stop_reason": "operator_stop"}
    assert "_generation_finish" not in claim
    assert retry_write(worker_engine, lambda db: worker.finish_job(db, claim, result, None))
    status, final, _hash, _count = stored_manifest()
    assert status == "succeeded" and final["job"]["status"] == "succeeded"
    assert final["baseline"]["manifest"] == launch["baseline"]["manifest"]
    assert final["generation"]["baseline_manifest_hash"] == manifest_hash


def test_legacy_manifest_state_across_reads_refresh_undo_and_generation(h, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(baseline_manifest, "capture_manifest", lambda *_: None)
        draft = h.shift(h.workspace("Synthetic legacy manifest draft"), people=[])["workspace"]

    deps = s.WorkspaceBaselineDependenciesPage.model_validate(
        h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/dependencies")
    )
    assert (deps.items, deps.total, deps.has_more, deps.manifest) == ([], 0, False, None)

    preview = s.BaselineRefreshPreview.model_validate(
        h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    )
    assert preview.manifest is None

    # Generation runs cleanly on a legacy baseline and exposes no manifest summary fields.
    job = h.command("coordinator", "job.create", {"workspace_id": draft["id"], "kind": "generation"},
                    revision=draft["revision"])["job"]
    while h.process_jobs():
        pass
    listed_legacy = next(
        row for row in h.get("coordinator", f"/api/jobs?workspace_id={draft['id']}")["jobs"]
        if row["id"] == job["id"]
    )
    assert listed_legacy["status"] == "succeeded"
    typed_result = s.JobResult.model_validate(listed_legacy["result"])
    assert typed_result.generation_manifest is not None
    assert typed_result.generation_manifest.baseline.manifest is None
    assert typed_result.generation_manifest.generation.baseline_manifest_hash is None
    assert typed_result.generation_manifest.generation.baseline_dependency_count is None

    # Use all defaults upgrades the draft to a manifested baseline; Undo restores the legacy state; Redo restores manifest.
    h.configure("categories", {"name": "Synthetic legacy change rank", "starts_on": "2020-01-01"})
    inputs = h.get("coordinator", f"/api/workspaces/{draft['id']}/inputs")
    upgraded = h.command("coordinator", "workspace.input.use_all_defaults", {
        "baseline_hash": inputs["baseline_hash"],
        "comparison_hash": inputs["comparison_hash"],
        "reason": "Synthetic upgrade legacy draft baseline",
    }, draft["id"], draft["revision"])["workspace"]
    upgraded_deps = s.WorkspaceBaselineDependenciesPage.model_validate(
        h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/dependencies?limit=500")
    )
    assert upgraded_deps.manifest is not None and upgraded_deps.total > 0

    undone = h.command("coordinator", "workspace.undo", {"reason": "Undo legacy upgrade"},
                       upgraded["id"], upgraded["revision"])["workspace"]
    undone_deps = s.WorkspaceBaselineDependenciesPage.model_validate(
        h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/dependencies")
    )
    assert (undone_deps.items, undone_deps.total, undone_deps.manifest) == ([], 0, None)

    redone = h.command("coordinator", "workspace.redo", {"reason": "Redo legacy upgrade"},
                       undone["id"], undone["revision"])["workspace"]
    redone_deps = s.WorkspaceBaselineDependenciesPage.model_validate(
        h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/dependencies?limit=500")
    )
    assert redone_deps.manifest is not None
    assert redone_deps.manifest.manifest_hash == upgraded_deps.manifest.manifest_hash
    assert redone_deps.total == upgraded_deps.total


def test_end_to_end_draft_change_refresh_decision_undo_redo_and_restore(h):
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.display_settings = {"autoschedule_animation": {"mode": "off"}}
        department.revision += 1

    # 1. Create draft -> initial baseline + manifest captured.
    draft = h.workspace("Synthetic E2E manifest lifecycle")
    page_1 = s.WorkspaceBaselineDependenciesPage.model_validate(
        h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/dependencies?limit=500")
    )
    assert page_1.manifest is not None and page_1.total > 0

    # 2. Department changes: add a synthetic category (duties) and change display setting (display).
    cat_1 = h.configure("categories", {"name": "Synthetic E2E rank one", "starts_on": "2020-01-01"})["record"]
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.display_settings = {"autoschedule_animation": {"mode": "fly"}}
        department.revision += 1

    preview_1 = s.BaselineRefreshPreview.model_validate(
        h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    )
    assert preview_1.manifest == page_1.manifest
    assert {change.source for change in preview_1.changes} >= {"duties", "display"}

    # 3. Apply refresh decision: accept duties, keep display draft setting.
    refreshed = h.command("coordinator", "workspace.baseline.refresh.apply", {
        "expected_baseline_hash": preview_1.baseline_hash,
        "expected_comparison_hash": preview_1.comparison_hash,
        "decisions": {"duties": "use_department", "display": "keep_draft"},
        "reason": "Synthetic accept duties and keep display",
    }, draft["id"], draft["revision"])["workspace"]

    page_2 = s.WorkspaceBaselineDependenciesPage.model_validate(
        h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/dependencies?limit=500")
    )
    assert page_2.manifest is not None
    assert page_2.manifest.manifest_hash != page_1.manifest.manifest_hash
    assert cat_1["id"] in {item.row_id for item in page_2.items}

    preview_2 = s.BaselineRefreshPreview.model_validate(
        h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    )
    assert preview_2.manifest == page_2.manifest
    assert [change.source for change in preview_2.changes] == ["display"]

    # 4. Another department change + Use all defaults -> Undo -> Redo synchronization.
    cat_2 = h.configure("categories", {"name": "Synthetic E2E rank two", "starts_on": "2020-01-01"})["record"]
    inputs = h.get("coordinator", f"/api/workspaces/{draft['id']}/inputs")
    after_all = h.command("coordinator", "workspace.input.use_all_defaults", {
        "baseline_hash": inputs["baseline_hash"],
        "comparison_hash": inputs["comparison_hash"],
        "reason": "Synthetic adopt all defaults",
    }, refreshed["id"], refreshed["revision"])["workspace"]
    page_3 = s.WorkspaceBaselineDependenciesPage.model_validate(
        h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/dependencies?limit=500")
    )
    assert page_3.manifest is not None
    assert cat_2["id"] in {item.row_id for item in page_3.items}

    undone = h.command("coordinator", "workspace.undo", {"reason": "Synthetic undo all defaults"},
                       after_all["id"], after_all["revision"])["workspace"]
    page_undo = s.WorkspaceBaselineDependenciesPage.model_validate(
        h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/dependencies?limit=500")
    )
    assert page_undo.manifest.manifest_hash == page_2.manifest.manifest_hash
    assert cat_1["id"] in {item.row_id for item in page_undo.items}
    assert cat_2["id"] not in {item.row_id for item in page_undo.items}
    preview_undo = s.BaselineRefreshPreview.model_validate(
        h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    )
    assert preview_undo.manifest == page_undo.manifest
    assert {"duties", "display"} <= {change.source for change in preview_undo.changes}

    redone = h.command("coordinator", "workspace.redo", {"reason": "Synthetic redo all defaults"},
                       undone["id"], undone["revision"])["workspace"]
    page_redo = s.WorkspaceBaselineDependenciesPage.model_validate(
        h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/dependencies?limit=500")
    )
    assert page_redo.manifest.manifest_hash == page_3.manifest.manifest_hash
    assert cat_2["id"] in {item.row_id for item in page_redo.items}

    # 5. Archive and restore keeps the latest baseline and every historical manifest intact.
    archived = h.command("coordinator", "workspace.archive", {"reason": "Synthetic archive draft"},
                         redone["id"], redone["revision"])["workspace"]
    restored = h.command("coordinator", "workspace.restore", {"reason": "Synthetic restore draft"},
                         archived["id"], archived["revision"])["workspace"]
    page_restored = s.WorkspaceBaselineDependenciesPage.model_validate(
        h.get("coordinator", f"/api/workspaces/{restored['id']}/baseline/dependencies?limit=500")
    )
    assert page_restored.manifest.manifest_hash == page_3.manifest.manifest_hash
    assert cat_2["id"] in {item.row_id for item in page_restored.items}

    with transaction(h.app.state.engine) as db:
        manifests = db.scalars(select(m.WorkspaceBaselineManifest).where(
            m.WorkspaceBaselineManifest.workspace_id == draft["id"]
        )).all()
        assert len(manifests) == 5
        assert all(baseline_manifest.manifest_is_intact(db, row) for row in manifests)
        current = latest_baseline(db, draft["id"])
        assert current is not None and current.id == page_restored.manifest.baseline_id
