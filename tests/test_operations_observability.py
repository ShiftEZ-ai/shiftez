"""Constructed queue observations, not measured production throughput or SLOs."""
from .clock_support import freeze_clock
import json
import uuid
from datetime import datetime, timedelta, timezone
import pytest
from sqlalchemy import func, select
from apps.api import models as m
from apps.api.db import transaction
from packages.domain.worker_contract import JOB_LEASE_SECONDS

NOW = datetime(2026, 9, 19, 12, tzinfo=timezone.utc)


def outbox(db, dept, state="queued", *, created=NOW, due=NOW, **values):
    event = m.Outbox(department_id=dept, event_key=str(uuid.uuid4()), kind="request", payload={"private_reason": "DO NOT DISCLOSE"},
                     state=state, created_at=created, next_attempt_at=due, **values)
    db.add(event); db.flush()
    return event.id


@pytest.mark.parametrize("role", ["admin", "coordinator", "approver", "credentialer", "staff"])
def test_observability_requires_explicit_operator_or_auditor(h, role):
    h.get(role, "/api/operations?state=failed", status=403)


@pytest.mark.parametrize("query", ["offset=-1", "offset=1000001", "offset=abc", "state=delivered", "state="])
def test_observability_rejects_invalid_page_and_state(h, query):
    h.get("operator", "/api/operations?" + query, status=422)


def test_all_old_failed_outbox_events_remain_discoverable_without_payloads(h):
    with transaction(h.app.state.engine, write=True) as db:
        dept = h.seed["department_id"]
        older = outbox(db, dept, "failed", created=NOW - timedelta(days=1))
        for _ in range(103): outbox(db, dept, "available_in_app")
    first = h.get("operator", "/api/operations")
    assert first["total"] == 104 and first["has_more"] and len(first["outbox"]) == 100
    second = h.get("operator", "/api/operations?offset=100")
    assert not second["has_more"] and len(second["outbox"]) == 4
    assert not ({r["id"] for r in first["outbox"]} & {r["id"] for r in second["outbox"]})
    only_failed = h.get("auditor", "/api/operations?state=failed")
    assert only_failed["total"] == 1 and only_failed["outbox"][0]["id"] == older
    assert "DO NOT DISCLOSE" not in json.dumps(first) + json.dumps(second) + json.dumps(only_failed)
    assert all("payload" not in r for r in first["outbox"])
    h.command("auditor", "outbox.retry", {"reason": "Read authority cannot retry"}, older, 1, status=403)


def test_queue_measurements_are_scoped_read_only_and_explicit_about_unknowns(h, monkeypatch):
    w = h.workspace()
    h.client("operator")  # Login before measuring append-only operation counts.
    with transaction(h.app.state.engine, write=True) as db:
        dept = h.seed["department_id"]
        other = m.Department(organisation_id=db.get(m.Department, dept).organisation_id, name="Foreign department")
        db.add(other); db.flush()
        outbox(db, other.id, "failed")
        outbox(db, dept, due=NOW-timedelta(seconds=30))
        outbox(db, dept, "retry", due=NOW+timedelta(seconds=20))
        for state, start, created in [("queued", None, NOW-timedelta(seconds=90)),
                                      ("running", NOW-timedelta(seconds=JOB_LEASE_SECONDS+1), NOW),
                                      ("running", None, NOW), ("succeeded", NOW, NOW)]:
            db.add(m.Job(department_id=dept, kind="validation", workspace_id=w["id"], requested_by=h.seed["identities"]["coordinator"],
                         status=state, started_at=start, created_at=created, input_fingerprint="f"*64, input_snapshot={"secret": "DO NOT DISCLOSE"}))
        db.add(m.ImportBatch(department_id=dept, workspace_id=w["id"], source_name="PRIVATE FILENAME", source_hash="e"*64,
                             rows=[{"sensitive": "DO NOT DISCLOSE"}], created_by=h.seed["identities"]["coordinator"],
                             workspace_revision=w["revision"], created_at=NOW-timedelta(seconds=120)))
    freeze_clock(monkeypatch, lambda: NOW)
    with transaction(h.app.state.engine) as db:
        before = {cls.__tablename__: db.scalar(select(func.count()).select_from(cls)) for cls in (m.AuditEvent, m.CommandReceipt, m.Outbox, m.Job)}
    response = h.get("operator", "/api/operations")
    metrics = response["metrics"]
    assert metrics["outbox_states"] == {"queued": 1, "retry": 1, "failed": 0, "available_in_app": 0, "superseded": 0, "sent": 0}
    assert metrics["outbox_due_count"] == 1 and metrics["outbox_oldest_due_age_seconds"] == 30
    assert metrics["oldest_queued_job_age_seconds"] == 90
    assert metrics["expired_running_job_leases"] == 1 and metrics["running_jobs_without_lease_start"] == 1
    assert metrics["latest_import_received_age_seconds"] == 120
    assert metrics["worker_liveness"] == "never_seen" and metrics["source_completeness"] == "unqualified"
    assert "PRIVATE FILENAME" not in json.dumps(response) and "DO NOT DISCLOSE" not in json.dumps(response)
    with transaction(h.app.state.engine) as db:
        after = {cls.__tablename__: db.scalar(select(func.count()).select_from(cls)) for cls in (m.AuditEvent, m.CommandReceipt, m.Outbox, m.Job)}
    assert before == after


def test_empty_and_future_dated_measurements_do_not_imply_health(h, monkeypatch):
    h.client("operator")
    freeze_clock(monkeypatch, lambda: NOW)
    empty = h.get("operator", "/api/operations")["metrics"]
    assert empty["outbox_oldest_due_age_seconds"] is None and empty["latest_import_received_at"] is None
    assert empty["worker_liveness"] == "never_seen"  # no worker has checked in, so not "healthy"
    with transaction(h.app.state.engine, write=True) as db:
        outbox(db, h.seed["department_id"], created=NOW+timedelta(days=1), due=NOW+timedelta(days=1))
    assert h.get("operator", "/api/operations")["metrics"]["outbox_due_count"] == 0


def test_open_operator_session_loses_observability_after_revocation(h):
    h.get("operator", "/api/operations")
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == h.seed["identities"]["operator"])).revoked = True
    h.get("operator", "/api/operations", status=403)


def test_failed_job_diagnostics_trace_build_and_worker_without_exposing_payloads(h, monkeypatch):
    from fastapi.testclient import TestClient
    from apps.api.version import __version__
    from apps.worker import main as worker

    w = h.workspace()
    h.client("operator")
    monkeypatch.setenv("ROTA_BUILD_COMMIT", "0123456789abcdef")
    monkeypatch.setenv("ROTA_BUILD_DATE", "2026-10-09T08:00:00Z")
    monkeypatch.setenv("ROTA_IMAGE_DIGEST", "ghcr.io/example-org/rota@sha256:" + "ab" * 32)
    worker._beat.clear()
    worker.heartbeat(h.app.state.engine)

    credential_marker = "DO NOT DISCLOSE CREDENTIAL MARKER"
    assignment_marker = "DO NOT DISCLOSE WORK ASSIGNMENT"
    raw_payload_marker = "DO NOT DISCLOSE RAW PAYLOAD"
    with transaction(h.app.state.engine, write=True) as db:
        dept = h.seed["department_id"]
        other = m.Department(organisation_id=db.get(m.Department, dept).organisation_id, name="Other dept")
        db.add(other); db.flush()
        foreign_ws = m.Workspace(
            department_id=other.id, name="Foreign rota",
            starts_on=NOW.date(), ends_on=(NOW + timedelta(days=7)).date(),
            created_by=h.seed["identities"]["coordinator"],
            last_edited_by=h.seed["identities"]["coordinator"],
        )
        db.add(foreign_ws); db.flush()
        db.add(m.Job(
            department_id=other.id, kind="validation", workspace_id=foreign_ws.id,
            requested_by=h.seed["identities"]["coordinator"], status="failed", error_code="FOREIGN_FAILURE",
            worker_id="foreign-worker", input_fingerprint="a" * 64,
            input_snapshot={"raw_payload": "DO NOT DISCLOSE FOREIGN"},
        ))
        queued = m.Job(
            department_id=dept, kind="validation", workspace_id=w["id"],
            requested_by=h.seed["identities"]["coordinator"], status="queued",
            input_fingerprint="b" * 64,
            input_snapshot={
                "assignments": [{"person": assignment_marker, "shift": "night"}],
                "credentials": {"bearer": credential_marker},
                "payload": raw_payload_marker,
            },
        )
        db.add(queued); db.flush()
        job_id = queued.id

    with transaction(h.app.state.engine, write=True) as db:
        claim = worker.claim_job(db, kinds=("validation",))
        assert claim is not None and claim["id"] == job_id
    with transaction(h.app.state.engine, write=True) as db:
        assert worker.finish_job(
            db, claim,
            {"assignments": [assignment_marker], "bearer": credential_marker},
            "SYNTHETIC_FAILURE",
            progress={"stage": "checking", "solution": {"pairs": [assignment_marker]}},
        )

    # Simulate a later worker rollout on the same worker_id; the failed job keeps the build that failed it.
    monkeypatch.setenv("ROTA_BUILD_COMMIT", "fedcba9876543210")
    worker._beat.clear()
    worker.heartbeat(h.app.state.engine)

    with transaction(h.app.state.engine) as db:
        before = {cls.__tablename__: db.scalar(select(func.count()).select_from(cls))
                  for cls in (m.AuditEvent, m.CommandReceipt, m.Outbox, m.Job)}

    response = h.get("operator", "/api/operations")
    assert response["build"] == {
        "version": __version__,
        "commit": "fedcba9",
        "build_date": "2026-10-09T08:00:00Z",
        "image_digest": "sha256:abababababab",
        "release": __version__ + "+fedcba9",
    }
    assert response["metrics"]["worker_id"] == worker.WORKER_ID
    assert response["metrics"]["worker_release"] == __version__ + "+fedcba9"
    assert len(response["failed_jobs"]) == 1
    entry = response["failed_jobs"][0]
    assert set(entry) == {
        "id", "kind", "status", "error_code", "attempts",
        "worker_id", "release", "created_at", "started_at", "completed_at",
    }
    assert entry["id"] == job_id
    assert entry["kind"] == "validation"
    assert entry["status"] == "failed"
    assert entry["error_code"] == "SYNTHETIC_FAILURE"
    assert entry["attempts"] == 1
    assert entry["worker_id"] == worker.WORKER_ID
    assert entry["release"] == __version__ + "+0123456"

    serialised = json.dumps(response)
    for forbidden in (credential_marker, assignment_marker, raw_payload_marker, "FOREIGN_FAILURE", "DO NOT DISCLOSE FOREIGN"):
        assert forbidden not in serialised
    assert all(key not in entry for key in ("payload", "payload_json", "input_snapshot", "result", "workspace_id", "requested_by"))

    with transaction(h.app.state.engine) as db:
        after = {cls.__tablename__: db.scalar(select(func.count()).select_from(cls))
                 for cls in (m.AuditEvent, m.CommandReceipt, m.Outbox, m.Job)}
    assert before == after

    with TestClient(h.app, base_url=h.settings.public_origin) as anonymous:
        assert anonymous.get("/api/operations").status_code == 401
    h.get("staff", "/api/operations", status=403)
    h.get("coordinator", "/api/operations", status=403)


def test_missing_worker_and_build_information_are_labelled_unknown(h, monkeypatch):
    from apps.api.version import __version__

    w = h.workspace()
    h.client("operator")
    monkeypatch.delenv("ROTA_BUILD_COMMIT", raising=False)
    monkeypatch.delenv("ROTA_BUILD_DATE", raising=False)
    monkeypatch.delenv("ROTA_IMAGE_DIGEST", raising=False)

    with transaction(h.app.state.engine, write=True) as db:
        dept = h.seed["department_id"]
        no_worker = m.Job(
            department_id=dept, kind="validation", workspace_id=w["id"],
            requested_by=h.seed["identities"]["coordinator"], status="failed",
            error_code=None, worker_id=None, input_fingerprint="c" * 64,
            input_snapshot={"payload": "DO NOT DISCLOSE"},
            completed_at=NOW,
        )
        worker_without_release = m.Job(
            department_id=dept, kind="generation", workspace_id=w["id"],
            requested_by=h.seed["identities"]["coordinator"], status="failed",
            error_code="WORKER_LEASE_EXPIRED", worker_id="orphaned-worker",
            input_fingerprint="d" * 64, input_snapshot={"payload": "DO NOT DISCLOSE"},
            completed_at=NOW - timedelta(seconds=10),
        )
        worker_with_heartbeat = m.Job(
            department_id=dept, kind="feasibility", workspace_id=w["id"],
            requested_by=h.seed["identities"]["coordinator"], status="failed",
            error_code="STALE_INPUTS", worker_id="hb-worker",
            input_fingerprint="e" * 64, input_snapshot={"payload": "DO NOT DISCLOSE"},
            completed_at=NOW - timedelta(seconds=20),
        )
        db.add_all([no_worker, worker_without_release, worker_with_heartbeat])
        db.add(m.WorkerHeartbeat(
            worker_id="hb-worker", started_at=NOW - timedelta(hours=2),
            last_seen_at=NOW - timedelta(hours=1), passes=3, release=__version__ + "+1122334",
        ))
        db.flush()
        no_worker_id, orphan_id, hb_id = no_worker.id, worker_without_release.id, worker_with_heartbeat.id

    freeze_clock(monkeypatch, lambda: NOW)
    response = h.get("operator", "/api/operations")
    assert response["build"] == {
        "version": __version__,
        "commit": "unknown",
        "build_date": "unknown",
        "image_digest": "unknown",
        "release": __version__,
    }
    assert response["metrics"]["worker_liveness"] == "not_responding"
    assert response["metrics"]["worker_id"] == "unknown"
    assert response["metrics"]["worker_release"] == "unknown"

    by_id = {row["id"]: row for row in response["failed_jobs"]}
    assert by_id[no_worker_id]["worker_id"] == "unknown"
    assert by_id[no_worker_id]["release"] == "unknown"
    assert by_id[no_worker_id]["error_code"] == "unknown"
    assert by_id[orphan_id]["worker_id"] == "orphaned-worker"
    assert by_id[orphan_id]["release"] == "unknown"
    assert by_id[hb_id]["worker_id"] == "hb-worker"
    assert by_id[hb_id]["release"] == __version__ + "+1122334"
    assert "DO NOT DISCLOSE" not in json.dumps(response)
