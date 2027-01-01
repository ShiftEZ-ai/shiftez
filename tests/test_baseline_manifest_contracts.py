"""Typed baseline manifest contracts and row-level API lifecycle coverage.

Covers:
- Strict write-contract validation and strict metadata privacy alongside tolerant
  deserialization for stored read values (unknown source/source_family, mode,
  refresh-preview status/unknown_sources/conflicts/decision_group, and
  JobResult.generation_manifest hashes/counts).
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
from datetime import date
import uuid

import pytest
from pydantic import ValidationError
from sqlalchemy import event, func, select, text

from apps.api import baseline_manifest, models as m
from apps.api.db import transaction
from apps.api.serialization import CANDIDATE_EVIDENCE_REF, CANDIDATE_EVIDENCE_VERSION, candidate_evidence_count
from apps.api.workspace_baselines import generation_result_manifest, latest as latest_baseline
from apps.worker import main as worker
from packages.contracts import schemas as s
from .api_reviewed_roles import TEAM
from .governance_support import identity
from .test_organisation_isolation import tenants  # noqa: F401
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

    # Write contracts remain strict for unknown sources and malformed hashes.
    with pytest.raises(ValidationError):
        s.WorkspaceBaselineScope.model_validate({"mode": "custom", "sources": ["unknown_source"]})
    with pytest.raises(ValidationError):
        s.WorkspaceBaselineRefreshInput.model_validate({
            "expected_comparison_hash": _hash("c"),
            "decisions": {"unknown_source": "use_department"},
        })
    with pytest.raises(ValidationError):
        s.WorkspaceBaselineRefreshInput.model_validate({
            "expected_baseline_hash": "not-a-sha256",
            "expected_comparison_hash": _hash("c"),
        })
    with pytest.raises(ValidationError):
        s.WorkspaceBaselineRefreshInput.model_validate({
            "expected_comparison_hash": "not-a-sha256",
        })
    with pytest.raises(ValidationError):
        s.InputUseDefault.model_validate({
            "group": "unknown_source",
            "comparison_hash": _hash("c"),
        })
    # Metadata privacy remains strict: unexpected/private keys are always rejected.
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


def test_stored_unknown_values_read_tolerantly_with_http_200(h, monkeypatch):
    """Stepping back after a newer version writes unknown stored values must still return HTTP 200 everywhere."""
    from apps.api import workspace_baselines

    draft = h.shift(h.workspace("Synthetic tolerant stored reads"), people=[])["workspace"]
    deps_path = f"/api/workspaces/{draft['id']}/baseline/dependencies"
    preview_path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"

    initial = s.WorkspaceBaselineDependenciesPage.model_validate(h.get("coordinator", f"{deps_path}?limit=500"))
    assert initial.manifest is not None
    base_total = initial.manifest.dependency_count
    base_captured = initial.manifest.captured_count
    duty_type_id = h.seed["type"]
    department_id = h.seed["department_id"]

    with transaction(h.app.state.engine, write=True) as db:
        baseline = latest_baseline(db, draft["id"])
        assert baseline is not None
        earlier_manifest = db.scalar(select(m.WorkspaceBaselineManifest).where(
            m.WorkspaceBaselineManifest.baseline_id == baseline.id
        ))
        assert earlier_manifest is not None
        # Append a newer immutable baseline + manifest row simulating data written by a future release.
        future_baseline = m.WorkspaceBaseline(
            department_id=baseline.department_id,
            workspace_id=baseline.workspace_id,
            workspace_revision=baseline.workspace_revision + 1,
            schema_version=baseline.schema_version,
            scope_mode=baseline.scope_mode,
            requested_sources=baseline.requested_sources,
            included_sources=baseline.included_sources,
            omitted_sources=baseline.omitted_sources,
            dependency_closure=baseline.dependency_closure,
            source_revisions=baseline.source_revisions,
            provenance=baseline.provenance,
            followed=baseline.followed,
            safety_receipts=baseline.safety_receipts,
            canonical_payload=baseline.canonical_payload,
            payload_hash=baseline.payload_hash,
            actor_id=baseline.actor_id,
        )
        db.add(future_baseline)
        db.flush()
        # An unknown source with a known mode (valid even under current SQL check constraints), and an unknown source with
        # an unknown mode and revision 0 (simulates stepping back from a newer schema). The digest covers them: a release
        # that records them signs them, and rows that do not match their digest are damage, not a later version.
        known_mode = {"source": "future_source", "entity_kind": "types", "entity_id": duty_type_id, "entity_revision": 1,
                      "row_hash": _hash("e"), "mode": "captured", "field_scope": ["name"], "history_id": None}
        unknown_mode = {"source": "future_mode_source", "entity_kind": "departments", "entity_id": department_id,
                        "entity_revision": 0, "row_hash": _hash("f"), "mode": "future_mode", "field_scope": ["name"],
                        "history_id": None}
        evidence = [*baseline_manifest._evidence(db, earlier_manifest), known_mode, unknown_mode]
        future_hash = baseline_manifest._evidence_hash(evidence)
        future_manifest = m.WorkspaceBaselineManifest(
            department_id=department_id,
            workspace_id=draft["id"],
            baseline_id=future_baseline.id,
            schema_version=earlier_manifest.schema_version,
            dependency_count=len(evidence),
            source_counts={**(earlier_manifest.source_counts or {}), "future_mode": 1},
            manifest_hash=future_hash,
            completeness=earlier_manifest.completeness,
        )
        db.add(future_manifest)
        db.flush()
        db.execute(text("PRAGMA ignore_check_constraints = ON"))
        try:
            db.add_all([m.WorkspaceBaselineDependency(department_id=department_id, manifest_id=future_manifest.id, **item)
                        for item in evidence])
            db.flush()
        finally:
            db.execute(text("PRAGMA ignore_check_constraints = OFF"))

    # 1. Baseline dependencies endpoint returns HTTP 200, preserves unknown strings, and keeps accurate counts.
    deps_reply = h.client("coordinator").get(deps_path, params={"limit": 500})
    assert deps_reply.status_code == 200, deps_reply.text
    deps_page = s.WorkspaceBaselineDependenciesPage.model_validate(deps_reply.json())
    assert deps_page.manifest is not None
    assert deps_page.manifest.manifest_hash == future_hash
    assert deps_page.total == deps_page.manifest.dependency_count == base_total + 2
    assert deps_page.manifest.captured_count == base_captured + 1
    known_mode_sum = (
        deps_page.manifest.captured_count
        + deps_page.manifest.live_count
        + deps_page.manifest.safety_overlay_count
        + deps_page.manifest.derived_count
    )
    assert known_mode_sum == deps_page.manifest.dependency_count - 1
    by_source = {item.source_family: item for item in deps_page.items}
    assert by_source["future_source"].source == "future_source"
    assert by_source["future_source"].mode == "captured"
    assert by_source["future_mode_source"].source == "future_mode_source"
    assert by_source["future_mode_source"].mode == "future_mode"
    assert by_source["future_mode_source"].row_revision == 0

    filtered_source = h.client("coordinator").get(deps_path, params={"source_family": "future_source", "limit": 500})
    assert filtered_source.status_code == 200, filtered_source.text
    filtered_source_page = s.WorkspaceBaselineDependenciesPage.model_validate(filtered_source.json())
    assert filtered_source_page.total == 1
    assert [item.source_family for item in filtered_source_page.items] == ["future_source"]
    assert filtered_source_page.manifest.dependency_count == base_total + 2

    filtered_mode = h.client("coordinator").get(deps_path, params={"mode": "future_mode", "limit": 500})
    assert filtered_mode.status_code == 200, filtered_mode.text
    filtered_mode_page = s.WorkspaceBaselineDependenciesPage.model_validate(filtered_mode.json())
    assert filtered_mode_page.total == 1
    assert [item.mode for item in filtered_mode_page.items] == ["future_mode"]

    # 2. Refresh preview returns HTTP 200 with unknown change statuses/sources/conflicts/decision_group.
    preview_reply = h.client("coordinator").get(preview_path)
    assert preview_reply.status_code == 200, preview_reply.text
    preview_data = s.BaselineRefreshPreview.model_validate(preview_reply.json())
    assert preview_data.manifest is not None and preview_data.manifest.manifest_hash == future_hash

    raw_preview = preview_reply.json()
    unknown_preview = {
        **raw_preview,
        "changes": [
            *raw_preview["changes"],
            {
                "source": "future_source",
                "status": "future_status",
                "snapshot_hash": _hash("1"),
                "department_hash": _hash("2"),
                "draft_hash": _hash("3"),
                "safety": False,
                "mandatory": False,
                "decision_group": "future_group",
            },
        ],
        "unknown_sources": ["future_source", "future_omitted"],
        "unknown_omitted_sources": ["future_omitted"],
        "conflicts": ["future_source"],
        "manifest": {**raw_preview["manifest"], "manifest_hash": "v2-non-sha256-hash"},
        "manifest_state": "future_state",
    }
    with monkeypatch.context() as patch:
        patch.setattr(workspace_baselines, "refresh_preview", lambda *_a, **_kw: unknown_preview)
        preview_unknown_reply = h.client("coordinator").get(preview_path)
    assert preview_unknown_reply.status_code == 200, preview_unknown_reply.text
    parsed_unknown_preview = s.BaselineRefreshPreview.model_validate(preview_unknown_reply.json())
    future_change = next(item for item in parsed_unknown_preview.changes if item.source == "future_source")
    assert future_change.status == "future_status"
    assert future_change.decision_group == "future_group"
    assert parsed_unknown_preview.unknown_sources == ["future_source", "future_omitted"]
    assert parsed_unknown_preview.unknown_omitted_sources == ["future_omitted"]
    assert parsed_unknown_preview.conflicts == ["future_source"]
    assert parsed_unknown_preview.manifest.manifest_hash == "v2-non-sha256-hash"
    assert parsed_unknown_preview.manifest_state == "future_state"
    assert preview_data.manifest_state == "intact"
    assert s.WorkspaceBaselineDependenciesPage.model_validate(
        {**deps_reply.json(), "manifest_state": "future_state"}
    ).manifest_state == "future_state"
    assert deps_page.manifest_state == "intact"
    assert deps_page.page_token
    direct_later_page = h.get("coordinator", f"{deps_path}?limit=1&offset=1")
    assert direct_later_page["items"] and direct_later_page["manifest_state"] == "intact"
    continued_page = h.get("coordinator", f"{deps_path}?limit=1&offset=1&page_token={deps_page.page_token}")
    assert continued_page["items"] and "manifest_state" not in continued_page  # verified continuation skips re-check

    # 3. Jobs endpoints and JobResult.generation_manifest return HTTP 200 with unknown hashes/counts preserved.
    job = h.command("coordinator", "job.create", {"workspace_id": draft["id"], "kind": "generation"},
                    revision=draft["revision"])["job"]
    while h.process_jobs():
        pass

    for view_name, path in (
        ("list", f"/api/jobs?workspace_id={draft['id']}"),
        ("detail", f"/api/jobs/{job['id']}"),
        ("detail_full", f"/api/jobs/{job['id']}?full=true"),
        ("status", f"/api/jobs/{job['id']}/status"),
    ):
        reply = h.client("coordinator").get(path)
        assert reply.status_code == 200, (view_name, reply.text)
        body = reply.json()
        row = next(item for item in body["jobs"] if item["id"] == job["id"]) if "jobs" in body else body["job"]
        typed = s.JobResult.model_validate(row["result"])
        if view_name == "list":
            assert typed.generation_manifest is not None, view_name
        if typed.generation_manifest is not None:
            assert typed.generation_manifest.baseline.manifest.manifest_hash == future_hash, view_name
            assert typed.generation_manifest.generation.baseline_manifest_hash == future_hash, view_name
            assert typed.generation_manifest.generation.baseline_dependency_count == base_total + 2, view_name

    stored_future_job = s.JobResult.model_validate({
        "status": "candidate_feasible",
        "solver_status": "OPTIMAL",
        "generation_manifest": {
            "format": 2,
            "baseline": {
                "id": deps_page.manifest.baseline_id,
                "hash": "legacy-baseline-hash",
                "snapshot_hash": "legacy-snapshot-hash",
                "included_sources": ["duties", "future_source"],
                "manifest_state": "future_state",
                "manifest": {
                    "id": deps_page.manifest.id,
                    "baseline_id": deps_page.manifest.baseline_id,
                    "workspace_id": draft["id"],
                    "manifest_hash": "legacy-hash-v0",
                    "dependency_count": -1,
                    "captured_count": 2,
                    "live_count": 1,
                    "safety_overlay_count": 0,
                    "derived_count": 1,
                    "future_mode_count": 3,
                },
            },
            "generation": {
                "engine": "cp_sat",
                "baseline_manifest_hash": "legacy-hash-v0",
                "baseline_dependency_count": -1,
                "baseline_dependency_counts": {
                    "captured": 2,
                    "live": 1,
                    "safety_overlay": 0,
                    "derived": 1,
                    "future_mode": 3,
                },
            },
        },
    })
    dumped_future = stored_future_job.model_dump(mode="json")
    assert dumped_future["generation_manifest"]["baseline"]["manifest_state"] == "future_state"
    assert dumped_future["generation_manifest"]["baseline"]["manifest"]["manifest_hash"] == "legacy-hash-v0"
    assert dumped_future["generation_manifest"]["baseline"]["manifest"]["future_mode_count"] == 3
    assert dumped_future["generation_manifest"]["generation"]["baseline_manifest_hash"] == "legacy-hash-v0"
    assert dumped_future["generation_manifest"]["generation"]["baseline_dependency_count"] == -1
    assert dumped_future["generation_manifest"]["generation"]["baseline_dependency_counts"]["future_mode"] == 3

    # Metadata privacy stays strict even under tolerant reads.
    with pytest.raises(ValidationError):
        s.BaselineDependencyMetadata.model_validate({"entity_kind": "types", "private_note": "secret"})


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
    while worker.process_one(owner, settings=h.settings):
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


def test_a_manifest_adds_its_rows_in_one_statement_whatever_they_leave_empty(h):
    seen = []
    event.listen(h.app.state.engine, "before_cursor_execute", lambda _c, _cur, statement, *_: seen.append(statement))
    workspace = h.workspace("Synthetic manifest batch")
    row = m.WorkspaceBaselineDependency
    with transaction(h.app.state.engine) as db:
        kept = db.scalar(select(func.count()).select_from(row).where(row.field_scope.is_not(None)))
        empty = db.scalar(select(func.count()).select_from(row).where(row.field_scope.is_(None)))
    assert workspace and kept and empty  # SQL NULL, not a JSON null
    manifests, batches = (sum(statement.startswith(f"INSERT INTO {table.__tablename__} ") for statement in seen)
                          for table in (m.WorkspaceBaselineManifest, row))
    assert batches == manifests > 0
