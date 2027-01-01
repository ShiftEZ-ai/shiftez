"""Generation jobs bind and verify immutable baseline manifest references across their lifecycle."""
from contextlib import contextmanager
from datetime import date
from uuid import uuid4

import pytest
from ortools.sat.python import cp_model
from sqlalchemy import delete, null, select, text, update

from apps.api import baseline_manifest, models as m
from apps.api.baseline_manifest import MANIFEST_REFERENCE
from apps.api.db import retry_write, transaction
from apps.api.errors import Problem
from apps.api.workspace_baselines import (baseline_reference, bind_generation_baseline_reference, generation_manifest,
                                          latest as latest_baseline, verify_generation_snapshot)
from apps.worker import main as worker
from packages.domain import cp_sat
from packages.domain.solver_control import SolverControl
from tests.test_autoschedule_budget_api import budget_h, start  # noqa: F401
from tests.test_autoschedule_budget_worker import expire
from tests.test_solver_diagnostic_continuation import shortfall


@contextmanager
def _writable(db, table, operation):
    """Suspend one immutability trigger, as damage below the application would get past it."""
    if db.get_bind().dialect.name == "sqlite":
        name = f"{table}_no_{operation}"
        definition = db.scalar(text("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = :name"), {"name": name})
        off, on = f"DROP TRIGGER {name}", definition
    else:
        off, on = (f"ALTER TABLE {table} {state} TRIGGER {table}_guard" for state in ("DISABLE", "ENABLE"))
    db.execute(text(off))
    yield
    db.execute(text(on))


def _manifest(db, baseline_id):
    manifest = db.scalar(select(m.WorkspaceBaselineManifest).where(
        m.WorkspaceBaselineManifest.baseline_id == baseline_id))
    assert manifest is not None
    return manifest


def _rewrite_manifest(db, manifest, **values):
    with _writable(db, "workspace_baseline_manifests", "update"):
        db.execute(update(m.WorkspaceBaselineManifest).where(
            m.WorkspaceBaselineManifest.id == manifest.id).values(**values))
    db.expire_all()


def _corrupt_dependency(db, baseline_id, mode="modify_row"):
    manifest, row = _manifest(db, baseline_id), m.WorkspaceBaselineDependency
    dep = db.scalar(select(row).where(row.manifest_id == manifest.id).limit(1))
    assert dep is not None
    if mode == "modify_row":
        with _writable(db, "workspace_baseline_dependencies", "update"):
            db.execute(update(row).where(row.id == dep.id).values(row_hash="0" * 64 if dep.row_hash != "0" * 64 else "1" * 64))
    elif mode == "modify_mode":
        with _writable(db, "workspace_baseline_dependencies", "update"):
            db.execute(update(row).where(row.id == dep.id).values(mode="live" if dep.mode != "live" else "captured"))
    elif mode == "delete_row":
        with _writable(db, "workspace_baseline_dependencies", "delete"):
            db.execute(delete(row).where(row.id == dep.id))
    elif mode == "insert_row":
        db.add(row(department_id=dep.department_id, manifest_id=manifest.id, source="derived", entity_kind="organisation",
                   entity_id=str(uuid4()), entity_revision=1, row_hash="f" * 64, mode="derived", field_scope=None,
                   history_id=None))
    elif mode == "manifest_hash":
        _rewrite_manifest(db, manifest, manifest_hash="0" * 64)
    elif mode == "dependency_count":
        _rewrite_manifest(db, manifest, dependency_count=manifest.dependency_count + 1)
    else:
        raise AssertionError(f"Unknown corruption mode: {mode}")
    db.flush()


def test_generation_queue_preparation_continuation_requeue_and_retry_bind_manifest_reference(budget_h, monkeypatch):
    h = budget_h
    engine = h.app.state.engine
    workspace, queued = start(h)

    with transaction(engine) as db:
        baseline = latest_baseline(db, workspace["id"])
        expected_manifest = baseline_manifest.baseline_manifest_summary(baseline)
        assert expected_manifest is not None
        row = db.get(m.Job, queued["id"])
        assert row.input_snapshot["baseline"][MANIFEST_REFERENCE] == expected_manifest

    # Preparation preserves the bound manifest reference.
    claim = retry_write(engine, worker.claim_job)
    assert claim["id"] == queued["id"]
    worker.prepare_deferred_generation(engine, claim, h.settings)
    with transaction(engine) as db:
        row = db.get(m.Job, queued["id"])
        assert row.input_snapshot["baseline"][MANIFEST_REFERENCE] == expected_manifest

    # Worker lease-expiry retry preserves and backfills missing manifest references on legacy pre-fix snapshots.
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, queued["id"])
        stripped_baseline = {k: v for k, v in row.input_snapshot["baseline"].items() if k != MANIFEST_REFERENCE}
        row.input_snapshot = {**row.input_snapshot, "baseline": stripped_baseline}
        expire(db, queued["id"])
    retried_claim = worker.claim_pending(engine)
    assert retried_claim["id"] == queued["id"]
    with transaction(engine) as db:
        row = db.get(m.Job, queued["id"])
        assert row.input_snapshot["baseline"][MANIFEST_REFERENCE] == expected_manifest

    # Non-deferred preparation fast path also binds a missing manifest reference on retry.
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, queued["id"])
        stripped_baseline = {k: v for k, v in row.input_snapshot["baseline"].items() if k != MANIFEST_REFERENCE}
        row.input_snapshot = {**row.input_snapshot, "baseline": stripped_baseline}
        retried_claim["input"] = row.input_snapshot
    worker.prepare_deferred_generation(engine, retried_claim, h.settings)
    with transaction(engine) as db:
        row = db.get(m.Job, queued["id"])
        assert row.input_snapshot["baseline"][MANIFEST_REFERENCE] == expected_manifest

    # Finish as needs_more_time with a saved checkpoint, then test continuation binding (including pre-fix backfill).
    h.command("coordinator", "job.cancel", {"reason": "Clear running attempt before continuation test"}, queued["id"])
    first_ws, first = start(h)
    with monkeypatch.context() as paused:
        paused.setattr(SolverControl, "solve", lambda *args: cp_model.UNKNOWN)
        assert worker.process_one(engine)
    with transaction(engine, write=True) as db:
        first_manifest = baseline_manifest.baseline_manifest_summary(latest_baseline(db, first_ws["id"]))
        previous = db.get(m.Job, first["id"])
        assert previous.result["status"] == "needs_more_time"
        assert previous.input_snapshot["baseline"][MANIFEST_REFERENCE] == first_manifest
        stripped = {k: v for k, v in previous.input_snapshot["baseline"].items() if k != MANIFEST_REFERENCE}
        previous.input_snapshot = {**previous.input_snapshot, "baseline": stripped}
    continued = h.command("coordinator", "job.continue", {"minutes": 3, "reason": "Continue search"}, first["id"])["job"]
    with transaction(engine) as db:
        row = db.get(m.Job, continued["id"])
        assert row.input_snapshot["baseline"][MANIFEST_REFERENCE] == first_manifest
    h.command("coordinator", "job.cancel", {"reason": "Clear queued continuation before requeue test"}, continued["id"])

    # Same-job conflict requeue (`requeue_conflicted_generation`) also binds the manifest reference.
    conflict_data = shortfall(h, quota=True)
    conflict_ws = h.detail(conflict_data["workspace"]["id"])["workspace"]
    conflict_job = h.command("coordinator", "job.create", {
        "workspace_id": conflict_ws["id"], "kind": "generation",
        "generation_options": {"on_conflict": "report"},
    }, revision=conflict_ws["revision"])["job"]
    assert worker.process_one(engine)
    with transaction(engine, write=True) as db:
        conflict_baseline = latest_baseline(db, conflict_ws["id"])
        conflict_manifest = baseline_manifest.baseline_manifest_summary(conflict_baseline)
        previous = db.get(m.Job, conflict_job["id"])
        assert previous.status == "succeeded" and previous.result["status"] == "requirements_conflict"
        assert previous.input_snapshot["baseline"][MANIFEST_REFERENCE] == conflict_manifest
        stripped = {k: v for k, v in previous.input_snapshot["baseline"].items() if k != MANIFEST_REFERENCE}
        previous.input_snapshot = {**previous.input_snapshot, "baseline": stripped}
    requeued = h.command("coordinator", "job.continue", {"reason": "Continue past strict conflict"}, conflict_job["id"])["job"]
    assert requeued["id"] == conflict_job["id"] and requeued["status"] == "queued"
    with transaction(engine) as db:
        row = db.get(m.Job, requeued["id"])
        assert row.input_snapshot["baseline"][MANIFEST_REFERENCE] == conflict_manifest


@pytest.mark.parametrize("corruption", ["modify_row", "delete_row", "insert_row"])
def test_corrupted_baseline_dependency_rows_fail_queued_generation_job_closed(budget_h, corruption):
    h = budget_h
    engine = h.app.state.engine
    workspace, queued = start(h)

    with transaction(engine, write=True) as db:
        baseline = latest_baseline(db, workspace["id"])
        row = db.get(m.Job, queued["id"])
        assert row.input_snapshot["baseline"][MANIFEST_REFERENCE]["baseline_id"] == baseline.id
        _corrupt_dependency(db, baseline.id, corruption)

    assert worker.process_one(engine)
    with transaction(engine) as db:
        failed = db.get(m.Job, queued["id"])
        assert failed.status == "failed"
        assert failed.error_code == "BASELINE_INVALID"
        assert failed.result is None


def test_corrupted_baseline_dependency_rows_fail_during_solve_retry_continuation_and_requeue(budget_h, monkeypatch):
    h = budget_h
    engine = h.app.state.engine

    # 1. Corrupt dependency rows after preparation, while the solver is running -> completion fails closed.
    ws_solve, job_solve = start(h)
    original_generate = cp_sat.generate

    def corrupt_during_solve(snapshot, *args, **kwargs):
        with transaction(engine, write=True) as db:
            baseline = latest_baseline(db, ws_solve["id"])
            _corrupt_dependency(db, baseline.id, "modify_row")
        return original_generate(snapshot, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(cp_sat, "generate", corrupt_during_solve)
        assert worker.process_one(engine)
    with transaction(engine) as db:
        failed = db.get(m.Job, job_solve["id"])
        assert failed.status == "failed" and failed.error_code == "BASELINE_INVALID" and failed.result is None

    # 2. Corrupt dependency rows before worker lease-expiry retry -> recovery fails the job closed instead of retrying.
    ws_retry, job_retry = start(h)
    claim = retry_write(engine, worker.claim_job)
    assert claim["id"] == job_retry["id"]
    worker.prepare_deferred_generation(engine, claim, h.settings)
    with transaction(engine, write=True) as db:
        baseline = latest_baseline(db, ws_retry["id"])
        _corrupt_dependency(db, baseline.id, "delete_row")
        expire(db, job_retry["id"])
    assert worker.claim_pending(engine) is None
    with transaction(engine) as db:
        failed = db.get(m.Job, job_retry["id"])
        assert failed.status == "failed" and failed.error_code == "BASELINE_INVALID" and failed.result is None

    # 3. Corrupt dependency rows before non-deferred retry preparation -> prepare_deferred_generation fails closed.
    ws_prep, job_prep = start(h)
    prep_claim = retry_write(engine, worker.claim_job)
    assert prep_claim["id"] == job_prep["id"]
    worker.prepare_deferred_generation(engine, prep_claim, h.settings)
    with transaction(engine, write=True) as db:
        baseline = latest_baseline(db, ws_prep["id"])
        _corrupt_dependency(db, baseline.id, "insert_row")
    with pytest.raises(Problem) as refused:
        worker.prepare_deferred_generation(engine, prep_claim, h.settings)
    assert refused.value.code == "BASELINE_INVALID"
    h.command("coordinator", "job.cancel", {"reason": "Clean up running test job"}, job_prep["id"])

    # 4. Corrupt dependency rows before continuation (`job.continue`) -> API fails closed with 409 BASELINE_INVALID.
    ws_cont, job_cont = start(h)
    with monkeypatch.context() as paused:
        paused.setattr(SolverControl, "solve", lambda *args: cp_model.UNKNOWN)
        assert worker.process_one(engine)
    with transaction(engine, write=True) as db:
        baseline = latest_baseline(db, ws_cont["id"])
        _corrupt_dependency(db, baseline.id, "modify_row")
    rejected = h.command("coordinator", "job.continue", {"minutes": 2, "reason": "Continue corrupted baseline"},
                         job_cont["id"], status=409)
    assert rejected["error"]["code"] == "BASELINE_INVALID"

    # 5. Corrupt dependency rows before conflict requeue (`requeue_conflicted_generation`) -> API fails closed.
    conflict_data = shortfall(h, quota=True)
    conflict_ws = h.detail(conflict_data["workspace"]["id"])["workspace"]
    conflict_job = h.command("coordinator", "job.create", {
        "workspace_id": conflict_ws["id"], "kind": "generation",
        "generation_options": {"on_conflict": "report"},
    }, revision=conflict_ws["revision"])["job"]
    assert worker.process_one(engine)
    with transaction(engine, write=True) as db:
        baseline = latest_baseline(db, conflict_ws["id"])
        _corrupt_dependency(db, baseline.id, "delete_row")
    rejected_requeue = h.command("coordinator", "job.continue", {"reason": "Requeue corrupted baseline"},
                                 conflict_job["id"], status=409)
    assert rejected_requeue["error"]["code"] == "BASELINE_INVALID"


def test_legacy_no_manifest_baseline_preserves_queue_prepare_continue_retry_and_completion(budget_h, monkeypatch):
    h = budget_h
    engine = h.app.state.engine

    with monkeypatch.context() as legacy:
        legacy.setattr(baseline_manifest, "capture_manifest", lambda *_: None)
        workspace, queued = start(h)

    with transaction(engine) as db:
        baseline = latest_baseline(db, workspace["id"])
        assert baseline is not None
        assert baseline_manifest.baseline_manifest_summary(baseline) is None
        row = db.get(m.Job, queued["id"])
        assert MANIFEST_REFERENCE not in row.input_snapshot["baseline"]
        assert "manifest" not in row.input_snapshot["generation_manifest"]["baseline"]

    with monkeypatch.context() as paused:
        paused.setattr(SolverControl, "solve", lambda *args: cp_model.UNKNOWN)
        assert worker.process_one(engine)
    with transaction(engine) as db:
        row = db.get(m.Job, queued["id"])
        assert row.status == "succeeded" and row.result["status"] == "needs_more_time"
        assert MANIFEST_REFERENCE not in row.input_snapshot["baseline"]

    continued = h.command("coordinator", "job.continue", {"minutes": 2, "reason": "Continue legacy baseline"},
                          queued["id"])["job"]
    with transaction(engine) as db:
        row = db.get(m.Job, continued["id"])
        assert MANIFEST_REFERENCE not in row.input_snapshot["baseline"]

    # Expire and retry the legacy-baseline continuation, then complete it.
    claim = retry_write(engine, worker.claim_job)
    assert claim["id"] == continued["id"]
    worker.prepare_deferred_generation(engine, claim, h.settings)
    with transaction(engine, write=True) as db:
        expire(db, continued["id"])
    assert worker.process_one(engine)
    with transaction(engine) as db:
        finished = db.get(m.Job, continued["id"])
        assert finished.status == "succeeded"
        assert finished.result["status"] == "candidate_feasible"
        assert MANIFEST_REFERENCE not in finished.input_snapshot["baseline"]


def test_finished_job_detail_status_and_list_manifest_handling_is_consistent(h):
    engine = h.app.state.engine
    # Create a sibling department with a person and rank so the whole org manifest exceeds caller-visible counts.
    with transaction(engine, write=True) as db:
        org = db.get(m.Organisation, h.seed["organisation_id"])
        org.share_people_between_departments = False
        sibling = m.Department(organisation_id=org.id, name="Synthetic sibling dept")
        db.add(sibling)
        db.flush()
        other_person = m.Person(organisation_id=org.id, display_name="Synthetic sibling person")
        db.add(other_person)
        db.flush()
        other_rank = m.Category(department_id=sibling.id, name="Synthetic sibling rank", starts_on=date(2020, 1, 1))
        db.add(other_rank)
        db.flush()
        db.add(m.Membership(department_id=sibling.id, person_id=other_person.id, category_id=other_rank.id,
                            starts_on=date(2020, 1, 1)))
        db.flush()

    workspace = h.shift(h.workspace("Finished manifest consistency"), people=[])["workspace"]
    expected = {k: v for k, v in h.get("coordinator", f"/api/workspaces/{workspace['id']}/baseline/dependencies")["manifest"].items()
                if k != "dependencies"}
    queued = h.command("coordinator", "job.create", {
        "workspace_id": workspace["id"], "kind": "generation",
    }, revision=workspace["revision"])["job"]
    assert worker.process_one(engine)

    with transaction(engine) as db:
        finished = db.get(m.Job, queued["id"])
        assert finished.status == "succeeded"
        whole = finished.input_snapshot["baseline"][MANIFEST_REFERENCE]["dependency_count"]
        assert whole > expected["dependency_count"]
        assert finished.input_snapshot["generation_manifest"]["baseline"]["manifest"]["dependency_count"] == whole

    # 1. Standard finished job: list, detail and full detail retain and scope the same generation_manifest.
    # The polled status reads no baseline rows, so it says neither totals nor a state.
    page = h.get("coordinator", f"/api/jobs?workspace_id={workspace['id']}")
    listed_job = next(row for row in page["jobs"] if row["id"] == queued["id"])
    listed_manifest = listed_job["result"]["generation_manifest"]
    expected_counts = {
        "captured": expected["captured_count"], "live": expected["live_count"],
        "safety_overlay": expected["safety_overlay_count"], "derived": expected["derived_count"],
    }
    for manifest in [
        listed_manifest,
        *(h.get("coordinator", path)["job"]["result"]["generation_manifest"]
          for path in (f"/api/jobs/{queued['id']}", f"/api/jobs/{queued['id']}?full=true")),
    ]:
        assert manifest == listed_manifest
        assert manifest["baseline"]["manifest"] == expected
        assert manifest["baseline"]["manifest_state"] == "intact"
        assert manifest["generation"]["baseline_manifest_hash"] == expected["manifest_hash"]
        assert manifest["generation"]["baseline_dependency_count"] == expected["dependency_count"]
        assert manifest["generation"]["baseline_dependency_counts"] == expected_counts
    polled = h.get("coordinator", f"/api/jobs/{queued['id']}/status")["job"]["result"].get("generation_manifest") or {}
    assert not {"manifest", "manifest_state"} & set(polled.get("baseline") or {})
    assert not any(key.startswith("baseline_") for key in polled.get("generation") or {})

    # 2. If a finished job's result payload itself retains generation_manifest (even without read_metadata),
    # detail scopes it consistently with list and strips manifests with a mismatched owner.
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, queued["id"])
        original_result = row.result
        original_metadata = row.read_metadata
        original_summary = row.result_summary
        stored_manifest = row.input_snapshot["generation_manifest"]
        db.execute(update(m.Job.__table__).where(m.Job.id == queued["id"]).values(
            result={**original_result, "generation_manifest": stored_manifest},
            read_metadata=null(),
            result_summary={"result": {**original_result, "generation_manifest": stored_manifest}},
        ))

    for suffix in ("", "?full=true"):
        detail_manifest = h.get("coordinator", f"/api/jobs/{queued['id']}{suffix}")["job"]["result"]["generation_manifest"]
        assert detail_manifest["baseline"]["manifest"] == expected
        assert detail_manifest["generation"]["baseline_dependency_count"] == expected["dependency_count"]
        assert detail_manifest["generation"]["baseline_dependency_counts"] == expected_counts

    with transaction(engine, write=True) as db:
        row = db.get(m.Job, queued["id"])
        mismatched = {**row.input_snapshot["generation_manifest"], "job": {"id": "other-job", "run_id": "other-job"}}
        db.execute(update(m.Job.__table__).where(m.Job.id == queued["id"]).values(
            result={**original_result, "generation_manifest": mismatched},
            result_summary={"result": {**original_result, "generation_manifest": mismatched}},
        ))

    for suffix in ("", "?full=true"):
        detail_result = h.get("coordinator", f"/api/jobs/{queued['id']}{suffix}")["job"]["result"]
        assert "generation_manifest" not in detail_result

    # 3. Restore normal finished job state, then corrupt WorkspaceBaselineDependency rows:
    # list, detail, full detail and refresh-preview must say so instead of publishing altered counts.
    with transaction(engine, write=True) as db:
        db.execute(update(m.Job.__table__).where(m.Job.id == queued["id"]).values(
            result=original_result, read_metadata=original_metadata, result_summary=original_summary))
        baseline = latest_baseline(db, workspace["id"])
        _corrupt_dependency(db, baseline.id, "insert_row")

    corrupted_list = next(row for row in h.get("coordinator", f"/api/jobs?workspace_id={workspace['id']}")["jobs"]
                          if row["id"] == queued["id"])["result"]["generation_manifest"]
    for manifest in [
        corrupted_list,
        *(h.get("coordinator", path)["job"]["result"]["generation_manifest"]
          for path in (f"/api/jobs/{queued['id']}", f"/api/jobs/{queued['id']}?full=true")),
    ]:
        assert "manifest" not in manifest["baseline"]
        assert manifest["baseline"]["manifest_state"] == "damaged"
        assert "baseline_manifest_hash" not in manifest["generation"]
        assert "baseline_dependency_count" not in manifest["generation"]
        assert "baseline_dependency_counts" not in manifest["generation"]
    preview = h.get("coordinator", f"/api/workspaces/{workspace['id']}/baseline/refresh-preview")
    assert (preview["manifest"], preview["manifest_state"]) == (None, "damaged")
    assert h.get("coordinator", f"/api/workspaces/{workspace['id']}/baseline/dependencies") == {
        "items": [], "total": 0, "limit": 100, "offset": 0, "has_more": False, "manifest": None,
        "manifest_state": "damaged"}

    # 4. Defense-in-depth: scoped_generation_manifest itself fails closed on a mismatched manifest hash.
    from apps.api.serialization import scoped_generation_manifest
    tampered_scoped = scoped_generation_manifest(
        {"generation_manifest": listed_manifest},
        {"state": "intact", "summary": {**expected, "manifest_hash": "0" * 64}})["generation_manifest"]
    assert tampered_scoped["baseline"]["manifest_state"] == "damaged"
    assert "manifest" not in tampered_scoped["baseline"]
    assert "baseline_manifest_hash" not in tampered_scoped["generation"]
    assert "baseline_dependency_count" not in tampered_scoped["generation"]
    assert "baseline_dependency_counts" not in tampered_scoped["generation"]


def test_worker_generation_paths_bind_organisation_for_manifest_rls(budget_h, monkeypatch):
    from apps.api import db as api_db

    h = budget_h
    engine = h.app.state.engine
    org_id = h.seed["organisation_id"]
    bound_calls = []
    real_bind = api_db.bind_organisation

    def record_bind(db, organisation_id):
        bound_calls.append(organisation_id)
        return real_bind(db, organisation_id)

    monkeypatch.setattr(worker, "bind_organisation", record_bind)

    _, queued = start(h)
    claim = retry_write(engine, worker.claim_job)
    assert claim["id"] == queued["id"]

    bound_calls.clear()
    worker.prepare_deferred_generation(engine, claim, h.settings)
    assert bound_calls == [org_id]

    # Lease recovery also binds the job's organisation before verifying its baseline manifest, and so does the claim.
    with transaction(engine, write=True) as db:
        expire(db, queued["id"])
    bound_calls.clear()
    retried = worker.claim_pending(engine)
    assert retried["id"] == queued["id"]
    assert bound_calls == [org_id, org_id]

    # Both prepare_generation_finish and direct finish_job bind the job's organisation.
    proposal = {"status": "candidate_feasible", "input_fingerprint": claim["input"]["fingerprint"],
                "additions": [], "removals": []}
    bound_calls.clear()
    prepared = worker.prepare_generation_finish(engine, retried, proposal, None, progress=None, error_detail=None)
    assert prepared is not None
    assert bound_calls == [org_id]

    bound_calls.clear()
    assert retry_write(engine, lambda db: worker.finish_job(db, retried, proposal, None))
    assert bound_calls == [org_id]


def test_terminal_worker_paths_bind_manifest_before_verify_and_fail_closed_on_corruption(budget_h):
    h = budget_h
    engine = h.app.state.engine

    # 1. prepare_generation_result / finish_job on a pre-fix snapshot without baseline['manifest']
    # binds the manifest and fails closed when WorkspaceBaselineDependency is corrupted.
    ws_finish, job_finish = start(h)
    claim = retry_write(engine, worker.claim_job)
    assert claim["id"] == job_finish["id"]
    worker.prepare_deferred_generation(engine, claim, h.settings)
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_finish["id"])
        stripped = {k: v for k, v in row.input_snapshot["baseline"].items() if k != MANIFEST_REFERENCE}
        row.input_snapshot = {**row.input_snapshot, "baseline": stripped}
        _corrupt_dependency(db, latest_baseline(db, ws_finish["id"]).id, "insert_row")
    proposal = {"status": "candidate_feasible", "input_fingerprint": claim["input"]["fingerprint"],
                "additions": [], "removals": []}
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, proposal, None))
    with transaction(engine) as db:
        failed = db.get(m.Job, job_finish["id"])
        assert failed.status == "failed" and failed.error_code == "BASELINE_INVALID" and failed.result is None

    # 2. retain_generation_completion on a pre-fix snapshot without baseline['manifest']
    # also binds the manifest before verifying and fails closed when dependency rows are corrupted.
    ws_retain, job_retain = start(h)
    claim2 = retry_write(engine, worker.claim_job)
    assert claim2["id"] == job_retain["id"]
    worker.prepare_deferred_generation(engine, claim2, h.settings)
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_retain["id"])
        stripped = {k: v for k, v in row.input_snapshot["baseline"].items() if k != MANIFEST_REFERENCE}
        row.input_snapshot = {**row.input_snapshot, "baseline": stripped}
        _corrupt_dependency(db, latest_baseline(db, ws_retain["id"]).id, "modify_row")
        with pytest.raises(Problem) as refused:
            worker.retain_generation_completion(db, row, proposal)
        assert refused.value.code == "BASELINE_INVALID"


@pytest.mark.parametrize("corruption", ["modify_row", "modify_mode", "delete_row", "insert_row", "manifest_hash",
                                        "dependency_count"])
def test_every_manifest_reader_and_writer_refuses_a_corrupted_manifest(h, corruption):
    engine = h.app.state.engine
    workspace = h.shift(h.workspace(f"Corrupt summary {corruption}"), people=[])["workspace"]
    dependencies = f"/api/workspaces/{workspace['id']}/baseline/dependencies"
    before = h.get("coordinator", dependencies)
    assert before["items"] and before["total"] > 0 and before["manifest"] is not None

    with transaction(engine, write=True) as db:
        baseline = latest_baseline(db, workspace["id"])
        assert baseline_manifest.baseline_manifest_summary(baseline) is not None
        _corrupt_dependency(db, baseline.id, corruption)

    # Opening the list or starting directly at a later page gets no rows and no numbers, and is told why.
    for query in ("", "?mode=live", "?source_family=derived", "?offset=1", "?limit=1&offset=1&page_token=forged",
                  "?limit=1&offset=1&page_token=%C3%A9"):
        page = h.get("coordinator", dependencies + query)
        assert (page["items"], page["total"], page["has_more"], page["manifest"]) == ([], 0, False, None), query
        assert page["manifest_state"] == "damaged", query
        assert "page_token" not in page, query
    preview = h.get("coordinator", f"/api/workspaces/{workspace['id']}/baseline/refresh-preview")
    assert (preview["manifest"], preview["manifest_state"]) == (None, "damaged")

    # Every internal use refuses, and a reference saved before manifests were bound never gains the damaged one.
    with transaction(engine) as db:
        draft, baseline = db.get(m.Workspace, workspace["id"]), latest_baseline(db, workspace["id"])
        unbound = {"baseline": baseline_reference(baseline)}
        assert MANIFEST_REFERENCE not in unbound["baseline"]
        for refuses in (
            lambda: baseline_manifest.baseline_manifest_summary(baseline),
            lambda: baseline_reference(baseline, include_manifest=True),
            lambda: generation_manifest(baseline, {"workspace": {"id": draft.id, "revision": draft.revision}}),
            lambda: verify_generation_snapshot(db, draft, unbound),
            lambda: bind_generation_baseline_reference(db, draft, unbound),
            lambda: baseline_manifest.copy_manifest(db, baseline, baseline),
        ):
            with pytest.raises(Problem) as refused:
                refuses()
            assert refused.value.code == "BASELINE_INVALID"
        assert MANIFEST_REFERENCE not in unbound["baseline"]

    rejected = h.command("coordinator", "job.create", {
        "workspace_id": workspace["id"], "kind": "generation",
    }, revision=workspace["revision"], status=409)
    assert rejected["error"]["code"] == "BASELINE_INVALID"


def test_a_rewritten_manifest_that_matches_its_own_rows_still_fails_the_run_bound_to_the_first(h):
    engine = h.app.state.engine
    workspace = h.shift(h.workspace("Rewritten manifest"), people=[])["workspace"]
    queued = h.command("coordinator", "job.create", {
        "workspace_id": workspace["id"], "kind": "generation"}, revision=workspace["revision"])["job"]

    with transaction(engine, write=True) as db:
        baseline = latest_baseline(db, workspace["id"])
        _corrupt_dependency(db, baseline.id, "delete_row")
        manifest = _manifest(db, baseline.id)
        rows = baseline_manifest._evidence(db, manifest)
        _rewrite_manifest(db, manifest, dependency_count=len(rows), manifest_hash=baseline_manifest._evidence_hash(rows))
        assert baseline_manifest.manifest_is_intact(db, _manifest(db, baseline.id))

    listed = next(row for row in h.get("coordinator", f"/api/jobs?workspace_id={workspace['id']}")["jobs"]
                  if row["id"] == queued["id"])["result"]["generation_manifest"]
    assert "manifest" not in listed["baseline"]
    assert "baseline_manifest_hash" not in listed["generation"]

    assert worker.process_one(engine)
    with transaction(engine) as db:
        failed = db.get(m.Job, queued["id"])
        assert (failed.status, failed.error_code, failed.result) == ("failed", "BASELINE_INVALID", None)


@pytest.mark.parametrize("key", [MANIFEST_REFERENCE, "manifest"])
@pytest.mark.parametrize("reference", ["not a manifest", {}, {"manifest_hash": None}])
def test_a_malformed_manifest_reference_is_refused(h, reference, key):
    engine = h.app.state.engine
    workspace = h.shift(h.workspace("Malformed manifest reference"), people=[])["workspace"]
    with transaction(engine) as db:
        draft, baseline = db.get(m.Workspace, workspace["id"]), latest_baseline(db, workspace["id"])
        with pytest.raises(Problem) as refused:
            verify_generation_snapshot(db, draft, {"baseline": {**baseline_reference(baseline), key: reference}})
        assert refused.value.code == "BASELINE_INVALID"


def test_the_list_of_runs_checks_a_shared_baseline_once(h, monkeypatch):
    """Each check reads and hashes every row of the manifest; the runs of a draft usually share one baseline."""
    workspace = h.shift(h.workspace("Runs of one baseline"), people=[])["workspace"]
    runs = []
    for _ in range(3):
        runs.append(h.command("coordinator", "job.create", {
            "workspace_id": workspace["id"], "kind": "generation"}, revision=workspace["revision"])["job"]["id"])
        assert worker.process_one(h.app.state.engine)
    checked, check = [], baseline_manifest.manifest_is_intact
    monkeypatch.setattr(baseline_manifest, "manifest_is_intact",
                        lambda db, manifest: checked.append(manifest.baseline_id) or check(db, manifest))
    listed = {row["id"]: row["result"]["generation_manifest"]["baseline"]
              for row in h.get("coordinator", f"/api/jobs?workspace_id={workspace['id']}")["jobs"]}
    assert set(listed) == set(runs) and all(baseline["manifest"]["manifest_hash"] for baseline in listed.values())
    assert checked == [next(iter(listed.values()))["id"]]


def test_refreshing_the_draft_baseline_records_damaged_rows_again(h):
    """What the panel tells a person to do when the rows cannot be read."""
    draft = h.workspace("Damaged rows, refreshed")
    dependencies = f"/api/workspaces/{draft['id']}/baseline/dependencies"
    with transaction(h.app.state.engine, write=True) as db:
        _corrupt_dependency(db, latest_baseline(db, draft["id"]).id)
    assert h.get("coordinator", dependencies)["manifest_state"] == "damaged"
    h.command("coordinator", "job.create", {"workspace_id": draft["id"], "kind": "generation"},
              revision=draft["revision"], status=409)
    h.refresh_draft_baseline(draft)
    page = h.get("coordinator", dependencies)
    assert page["items"] and page["manifest"]["dependency_count"] == page["total"]
    assert page["manifest_state"] == "intact"


def test_a_baseline_from_before_rows_were_recorded_is_not_called_damaged(h, monkeypatch):
    with monkeypatch.context() as legacy:
        legacy.setattr(baseline_manifest, "capture_manifest", lambda *_: None)
        draft = h.shift(h.workspace("Before rows were recorded"), people=[])["workspace"]
    queued = h.command("coordinator", "job.create", {"workspace_id": draft["id"], "kind": "generation"},
                       revision=draft["revision"])["job"]
    assert worker.process_one(h.app.state.engine)
    for query in ("", "?offset=100"):
        page = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/dependencies{query}")
        assert (page["items"], page["manifest"], page["manifest_state"]) == ([], None, "not_recorded"), query
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    assert (preview["manifest"], preview["manifest_state"]) == (None, "not_recorded")
    listed = next(row for row in h.get("coordinator", f"/api/jobs?workspace_id={draft['id']}")["jobs"]
                  if row["id"] == queued["id"])
    for run in (listed, h.get("coordinator", f"/api/jobs/{queued['id']}")["job"]):
        assert run["status"] == "succeeded"
        baseline = run["result"]["generation_manifest"]["baseline"]
        assert baseline["manifest_state"] == "not_recorded" and "manifest" not in baseline


def test_a_manifest_in_the_format_of_a_later_version_is_not_called_damaged(h):
    """During an update an older API and worker meet it. They cannot check it, say so, and go on with its runs."""
    engine = h.app.state.engine
    draft = h.shift(h.workspace("Format of a later version"), people=[])["workspace"]
    with transaction(engine, write=True) as db:
        baseline = latest_baseline(db, draft["id"])
        _rewrite_manifest(db, _manifest(db, baseline.id), manifest_hash="7" * 64,
                          schema_version=baseline_manifest.MANIFEST_FORMAT + 1)
    for query in ("", "?offset=1"):
        page = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/dependencies{query}")
        assert (page["items"], page["manifest"], page["manifest_state"]) == ([], None, "unknown_format"), query
    assert h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")["manifest_state"] == "unknown_format"

    queued = h.command("coordinator", "job.create", {"workspace_id": draft["id"], "kind": "generation"},
                       revision=draft["revision"])["job"]
    # A worker is lost on the way, so the run is bound at the queue, the preparation, the recovery and the finish.
    claim = worker.claim_pending(engine)
    worker.prepare_deferred_generation(engine, claim, h.settings)
    with transaction(engine, write=True) as db:
        expire(db, queued["id"])
    assert worker.process_one(engine)
    with transaction(engine) as db:
        run = db.get(m.Job, queued["id"])
        assert (run.status, run.attempts, run.error_code) == ("succeeded", 2, None)
        assert run.input_snapshot["baseline"][MANIFEST_REFERENCE]["manifest_hash"] == "7" * 64
    detail = h.get("coordinator", f"/api/jobs/{queued['id']}")["job"]["result"]["generation_manifest"]["baseline"]
    assert detail["manifest_state"] == "unknown_format" and "manifest" not in detail

    # The run stays bound to its manifest: another hash is refused, whatever the format.
    with transaction(engine, write=True) as db:
        run = db.get(m.Job, queued["id"])
        _rewrite_manifest(db, _manifest(db, latest_baseline(db, draft["id"]).id), manifest_hash="8" * 64)
        with pytest.raises(Problem, match="no longer matches its reference"):
            verify_generation_snapshot(db, db.get(m.Workspace, draft["id"]), run.input_snapshot)


def test_undo_of_a_later_version_manifest_reports_unavailable_not_not_recorded(h):
    """Restoring a baseline whose manifest used a later format must not report `not_recorded`."""
    from tests.test_draft_config_items import step, take_all_defaults, two_department_changes

    engine = h.app.state.engine
    draft, *_ = two_department_changes(h)
    with transaction(engine, write=True) as db:
        baseline = latest_baseline(db, draft["id"])
        _rewrite_manifest(db, _manifest(db, baseline.id), manifest_hash="7" * 64,
                          schema_version=baseline_manifest.MANIFEST_FORMAT + 1)

    draft = take_all_defaults(h, draft)
    draft = step(h, draft, "undo")
    for query in ("", "?offset=1"):
        page = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/dependencies{query}")
        assert (page["items"], page["total"], page["has_more"], page["manifest"], page["manifest_state"]) == (
            [], 0, False, None, "unavailable"), query
        assert "page_token" not in page, query
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    assert (preview["manifest"], preview["manifest_state"]) == (None, "unavailable")

    draft = h.shift(draft, people=[])["workspace"]
    queued = h.command("coordinator", "job.create", {"workspace_id": draft["id"], "kind": "generation"},
                       revision=draft["revision"])["job"]
    assert worker.process_one(engine)
    listed = next(row for row in h.get("coordinator", f"/api/jobs?workspace_id={draft['id']}")["jobs"]
                  if row["id"] == queued["id"])
    for run in (listed, h.get("coordinator", f"/api/jobs/{queued['id']}")["job"]):
        assert run["status"] == "succeeded"
        baseline_info = run["result"]["generation_manifest"]["baseline"]
        assert baseline_info["manifest_state"] == "unavailable" and "manifest" not in baseline_info
        assert "baseline_manifest_hash" not in run["result"]["generation_manifest"]["generation"]

    # A second restore (copying an already unavailable copy) still preserves `unavailable`.
    draft2, *_ = two_department_changes(h)
    with transaction(engine, write=True) as db:
        baseline2 = latest_baseline(db, draft2["id"])
        _rewrite_manifest(db, _manifest(db, baseline2.id), manifest_hash="7" * 64,
                          schema_version=baseline_manifest.MANIFEST_FORMAT + 1)
    draft2 = step(h, take_all_defaults(h, draft2), "undo")
    draft2 = step(h, step(h, draft2, "redo"), "undo")
    again = h.get("coordinator", f"/api/workspaces/{draft2['id']}/baseline/dependencies")
    assert (again["items"], again["manifest"], again["manifest_state"]) == ([], None, "unavailable")


def test_a_list_of_rows_is_checked_when_it_is_opened_not_on_every_page(h, monkeypatch):
    other_draft = h.workspace("Other baseline")
    other_token = h.get("coordinator", f"/api/workspaces/{other_draft['id']}/baseline/dependencies?limit=1")["page_token"]
    draft = h.workspace("Pages of one list")
    checked, real = [], baseline_manifest.manifest_is_intact
    monkeypatch.setattr(baseline_manifest, "manifest_is_intact",
                        lambda db, manifest: checked.append(manifest.id) or real(db, manifest))
    dependencies = f"/api/workspaces/{draft['id']}/baseline/dependencies?limit=1"
    first = h.get("coordinator", dependencies)
    assert first["manifest_state"] == "intact" and first["page_token"]
    assert other_token and other_token != first["page_token"]
    second = h.get("coordinator", f"{dependencies}&offset=1&page_token={first['page_token']}")
    assert second.get("manifest_state") is None and second["page_token"] == first["page_token"]
    assert len(checked) == 1
    assert second["items"] and second["items"] != first["items"] and second["manifest"] == first["manifest"]

    # A direct caller starting at a later page without a continuation token is checked, then can continue without re-hashing.
    direct = h.get("coordinator", dependencies + "&offset=1")
    assert direct["manifest_state"] == "intact" and direct["page_token"] == first["page_token"]
    assert len(checked) == 2
    third = h.get("coordinator", f"{dependencies}&offset=2&page_token={direct['page_token']}")
    assert third.get("manifest_state") is None and len(checked) == 2

    # A non-ASCII continuation token is rejected without error and triggers a full manifest verification.
    non_ascii = h.get("coordinator", dependencies + "&offset=1&page_token=%C3%A9")
    assert non_ascii["manifest_state"] == "intact" and non_ascii["page_token"] == first["page_token"]
    assert non_ascii["items"] == direct["items"] and len(checked) == 3

    # A continuation token from another baseline is rejected just like an unknown token and triggers a full check.
    foreign = h.get("coordinator", f"{dependencies}&offset=1&page_token={other_token}")
    assert foreign["manifest_state"] == "intact" and foreign["page_token"] == first["page_token"]
    assert foreign["items"] == direct["items"] and len(checked) == 4
