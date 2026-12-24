"""Constructed queue observations, not measured production throughput or SLOs."""
from .clock_support import freeze_clock
import json
import uuid
from datetime import datetime, timedelta, timezone
import pytest
from sqlalchemy import event, func, select, update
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


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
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


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize("queue", ["outbox", "job"])
def test_a_queues_counts_and_age_describe_one_moment(h, monkeypatch, queue):
    """The last waiting row leaves its queue right after the statement that read its age (issue 4394)."""
    w = h.workspace()
    h.client("operator")
    dept = h.seed["department_id"]
    with transaction(h.app.state.engine, write=True) as db:
        if queue == "outbox":
            cls, done, ident = m.Outbox, {"state": "available_in_app"}, outbox(db, dept, due=NOW-timedelta(seconds=30))
        else:
            job = m.Job(department_id=dept, kind="validation", workspace_id=w["id"], requested_by=h.seed["identities"]["coordinator"],
                        status="queued", created_at=NOW-timedelta(seconds=30), input_fingerprint="f"*64, input_snapshot={})
            db.add(job); db.flush()
            cls, done, ident = m.Job, {"status": "succeeded"}, job.id
    freeze_clock(monkeypatch, lambda: NOW)
    left = []

    def leave(_connection, _cursor, statement, *_):
        if not left and "min(" in statement and f"FROM {cls.__tablename__}" in statement:
            left.append(ident)
            with transaction(h.app.state.engine, write=True) as db:
                db.execute(update(cls).where(cls.id == ident).values(**done))

    def seen():
        metrics = h.get("operator", "/api/operations")["metrics"]
        if queue == "outbox":
            return metrics["outbox_states"]["queued"], metrics["outbox_due_count"], metrics["outbox_oldest_due_age_seconds"]
        return metrics["job_states"]["queued"], metrics["oldest_queued_job_age_seconds"]

    event.listen(h.app.state.engine, "after_cursor_execute", leave)
    try:
        during = seen()
    finally:
        event.remove(h.app.state.engine, "after_cursor_execute", leave)
    assert left == [ident]
    assert during == ((1, 1, 30) if queue == "outbox" else (1, 30))
    assert seen() == ((0, 0, None) if queue == "outbox" else (0, None))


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
        "phase_timings", "correlation_id", "trace_id",
        "attempt_history",
    }
    assert entry["id"] == job_id
    assert entry["kind"] == "validation"
    assert entry["status"] == "failed"
    assert entry["error_code"] == "SYNTHETIC_FAILURE"
    assert entry["attempts"] == 1
    assert entry["worker_id"] == worker.WORKER_ID
    assert entry["release"] == __version__ + "+0123456"
    assert len(entry["attempt_history"]) == 1
    assert entry["attempt_history"][0]["attempt"] == 1
    assert entry["attempt_history"][0]["worker_id"] == worker.WORKER_ID
    assert entry["attempt_history"][0]["release"] == __version__ + "+0123456"
    assert entry["attempt_history"][0]["status"] == "failed"
    assert entry["attempt_history"][0]["error_code"] == "SYNTHETIC_FAILURE"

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
    assert by_id[no_worker_id]["attempt_history"] == []
    assert "DO NOT DISCLOSE" not in json.dumps(response)


def test_failed_job_attempt_history_preserves_distinct_builds_across_retries(h, monkeypatch):
    from apps.api.version import __version__
    from apps.worker import main as worker

    w = h.workspace()
    h.client("operator")
    t1 = NOW
    t2 = NOW + timedelta(seconds=JOB_LEASE_SECONDS + 30)

    # Attempt 1 on worker-build-a (release build-1) loses its lease.
    monkeypatch.setattr(worker, "WORKER_ID", "worker-build-a")
    monkeypatch.setenv("ROTA_BUILD_COMMIT", "build-1")
    freeze_clock(monkeypatch, lambda: t1)
    worker._beat.clear()
    worker.heartbeat(h.app.state.engine)
    with transaction(h.app.state.engine, write=True) as db:
        queued = m.Job(
            department_id=h.seed["department_id"], kind="validation", workspace_id=w["id"],
            requested_by=h.seed["identities"]["coordinator"], status="queued",
            input_fingerprint="a" * 64,
            input_snapshot={"assignments": [{"person": "DO NOT DISCLOSE A1"}], "credentials": {"token": "SECRET-A1"}},
        )
        db.add(queued); db.flush()
        job_id = queued.id
    with transaction(h.app.state.engine, write=True) as db:
        claim_1 = worker.claim_job(db, kinds=("validation",))
        assert claim_1 is not None and claim_1["id"] == job_id

    # Attempt 2 on worker-build-b (release build-2) recovers the expired lease, claims attempt 2, and fails it.
    monkeypatch.setattr(worker, "WORKER_ID", "worker-build-b")
    monkeypatch.setenv("ROTA_BUILD_COMMIT", "build-2")
    freeze_clock(monkeypatch, lambda: t2)
    worker._beat.clear()
    worker.heartbeat(h.app.state.engine)
    with transaction(h.app.state.engine, write=True) as db:
        claim_2 = worker.claim_job(db, kinds=("validation",))
        assert claim_2 is not None and claim_2["id"] == job_id
    with transaction(h.app.state.engine, write=True) as db:
        assert worker.finish_job(
            db, claim_2,
            {"assignments": ["DO NOT DISCLOSE A2"]},
            "SYNTHETIC_RETRY_FAILURE",
        )

    # Pre-claim rejection (ACCESS_REVOKED) also records build attribution in attempt_history.
    with transaction(h.app.state.engine, write=True) as db:
        revoked_job = m.Job(
            department_id=h.seed["department_id"], kind="validation", workspace_id=w["id"],
            requested_by=h.seed["identities"]["staff"], status="queued",
            input_fingerprint="b" * 64, input_snapshot={"secret": "DO NOT DISCLOSE REVOKED"},
        )
        db.add(revoked_job); db.flush()
        revoked_id = revoked_job.id
    with transaction(h.app.state.engine, write=True) as db:
        assert worker.claim_job(db, kinds=("validation",)) is None

    response = h.get("operator", "/api/operations")
    by_id = {row["id"]: row for row in response["failed_jobs"]}
    retried = by_id[job_id]
    assert retried["attempts"] == 2
    assert retried["worker_id"] == "worker-build-b"
    assert retried["release"] == __version__ + "+build-2"
    history = retried["attempt_history"]
    assert len(history) == 2
    assert history[0]["attempt"] == 1
    assert history[0]["worker_id"] == "worker-build-a"
    assert history[0]["release"] == __version__ + "+build-1"
    assert history[0]["status"] == "lease_expired"
    assert history[0]["error_code"] == "WORKER_LEASE_EXPIRED"
    assert history[0]["started_at"] is not None and history[0]["completed_at"] is not None
    assert history[1]["attempt"] == 2
    assert history[1]["worker_id"] == "worker-build-b"
    assert history[1]["release"] == __version__ + "+build-2"
    assert history[1]["status"] == "failed"
    assert history[1]["error_code"] == "SYNTHETIC_RETRY_FAILURE"
    assert history[1]["started_at"] is not None and history[1]["completed_at"] is not None

    revoked = by_id[revoked_id]
    assert len(revoked["attempt_history"]) == 1
    assert revoked["attempt_history"][0]["worker_id"] == "worker-build-b"
    assert revoked["attempt_history"][0]["release"] == __version__ + "+build-2"
    assert revoked["attempt_history"][0]["error_code"] == "ACCESS_REVOKED"
    serialised = json.dumps(response)
    for forbidden in ("DO NOT DISCLOSE A1", "SECRET-A1", "DO NOT DISCLOSE A2", "DO NOT DISCLOSE REVOKED"):
        assert forbidden not in serialised


def test_worker_health_distinguishes_never_seen_stale_and_unreported_version_as_unknown(h, monkeypatch):
    from apps.api.version import __version__

    h.client("operator")
    freeze_clock(monkeypatch, lambda: NOW)

    # 1. Never seen -> unknown (never conflated with "stopped").
    ops_never = h.get("operator", "/api/operations")["metrics"]
    about_never = h.get("operator", "/api/about")
    assert ops_never["worker_liveness"] == "never_seen"
    assert ops_never["worker_health"] == "unknown"
    assert ops_never["worker_health_reason"] == "never_seen"
    assert about_never["worker"] is None
    assert about_never["worker_health"] == "unknown"
    assert about_never["worker_health_reason"] == "never_seen"
    assert "stopped" not in json.dumps(ops_never)

    # 2. Stale heartbeat -> not_responding + unknown (reason: stale), never "stopped".
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.WorkerHeartbeat(
            worker_id="stale-worker",
            started_at=NOW - timedelta(hours=2),
            last_seen_at=NOW - timedelta(hours=1),
            passes=5,
            release=__version__ + "+stale-1",
        ))
    ops_stale = h.get("operator", "/api/operations")["metrics"]
    about_stale = h.get("operator", "/api/about")
    assert ops_stale["worker_liveness"] == "not_responding"
    assert ops_stale["worker_health"] == "unknown"
    assert ops_stale["worker_health_reason"] == "stale"
    assert about_stale["worker"] is None
    assert about_stale["worker_health"] == "unknown"
    assert about_stale["worker_health_reason"] == "stale"
    assert "stopped" not in json.dumps(ops_stale)

    # 3. Fresh heartbeat with unreported version -> running + unknown (reason: unreported_version).
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.WorkerHeartbeat(
            worker_id="versionless-worker",
            started_at=NOW - timedelta(minutes=5),
            last_seen_at=NOW - timedelta(seconds=5),
            passes=2,
            release=None,
        ))
    ops_unreported = h.get("operator", "/api/operations")["metrics"]
    about_unreported = h.get("operator", "/api/about")
    assert ops_unreported["worker_liveness"] == "running"
    assert ops_unreported["worker_health"] == "unknown"
    assert ops_unreported["worker_health_reason"] == "unreported_version"
    assert ops_unreported["worker_release"] == "unknown"
    assert about_unreported["worker_health"] == "unknown"
    assert about_unreported["worker_health_reason"] == "unreported_version"

    # 4. Fresh heartbeat with reported version -> running + healthy.
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.WorkerHeartbeat(
            worker_id="healthy-worker",
            started_at=NOW - timedelta(minutes=2),
            last_seen_at=NOW,
            passes=4,
            release=__version__ + "+live-1",
        ))
    ops_healthy = h.get("operator", "/api/operations")["metrics"]
    about_healthy = h.get("operator", "/api/about")
    assert ops_healthy["worker_liveness"] == "running"
    assert ops_healthy["worker_health"] == "healthy"
    assert ops_healthy["worker_health_reason"] is None
    assert ops_healthy["worker_release"] == __version__ + "+live-1"
    assert about_healthy["worker_health"] == "healthy"
    assert about_healthy["worker_health_reason"] is None


def test_operations_and_operator_job_history_redact_person_ids_workspace_service_windows_and_payloads(h):
    from fastapi.testclient import TestClient

    w = h.workspace()
    person_id = h.seed["people"][0]
    requester_id = h.seed["identities"]["coordinator"]
    service_id = "svc-secret-9999"
    duty_window = "2026-10-12T08:00/2026-10-12T20:00"
    assignment_marker = "ASSIGNMENT-SECRET-MARKER"
    credential_marker = "BEARER-SECRET-TOKEN-XYZ"
    raw_payload_marker = "RAW-PAYLOAD-SECRET-BODY"

    with transaction(h.app.state.engine, write=True) as db:
        dept = h.seed["department_id"]
        db.add(m.Outbox(
            department_id=dept,
            event_key=f"swap:offer:{person_id}:{service_id}",
            kind="swap_offer",
            payload={"person_id": person_id, "raw_payload": raw_payload_marker, "bearer": credential_marker},
            state="failed",
            created_at=NOW,
            next_attempt_at=NOW,
        ))
        db.add(m.Job(
            department_id=dept,
            kind="generation",
            workspace_id=w["id"],
            requested_by=requester_id,
            status="failed",
            error_code="SYNTHETIC_FAILURE",
            attempts=1,
            worker_id="worker-redact",
            input_fingerprint="f" * 64,
            input_snapshot={
                "service_id": service_id,
                "duty_window": duty_window,
                "assignments": [{"person_id": person_id, "label": assignment_marker}],
                "credentials": {"token": credential_marker},
                "raw_payload": raw_payload_marker,
            },
            result={"assignments": [assignment_marker], "service_id": service_id},
            completed_at=NOW,
        ))

    ops = h.get("operator", "/api/operations")
    assert len(ops["outbox"]) == 1
    outbox_row = ops["outbox"][0]
    assert outbox_row["event_key"].startswith("swap_offer:")
    assert person_id not in outbox_row["event_key"]
    assert service_id not in outbox_row["event_key"]

    jobs_resp = h.get("operator", "/api/jobs?status=failed")
    assert len(jobs_resp["jobs"]) == 1
    job_row = jobs_resp["jobs"][0]
    assert set(job_row) == {
        "id", "kind", "status", "error_code", "attempts",
        "worker_id", "release", "created_at", "started_at", "completed_at",
        "revision", "phase_timings", "correlation_id", "trace_id", "attempt_history",
    }
    for forbidden_key in ("requested_by", "workspace_id", "input_snapshot", "result", "progress", "raw_payload"):
        assert forbidden_key not in job_row

    combined = json.dumps(ops) + json.dumps(jobs_resp)
    for forbidden in (person_id, requester_id, w["id"], service_id, duty_window,
                      assignment_marker, credential_marker, raw_payload_marker):
        assert forbidden not in combined

    # Operator filtering /api/jobs by workspace_id still receives redacted metadata only (no workspace/undo details).
    filtered = h.get("operator", "/api/jobs?workspace_id=" + w["id"])
    assert "workspace" not in filtered and "generation_defaults" not in filtered
    assert len(filtered["jobs"]) == 1
    assert set(filtered["jobs"][0]) == set(job_row)
    filtered_json = json.dumps(filtered)
    for forbidden in (person_id, requester_id, w["id"], service_id, duty_window,
                      assignment_marker, credential_marker, raw_payload_marker):
        assert forbidden not in filtered_json
    h.get("operator", f"/api/jobs?workspace_id={w['id']}&undo_revision={w['revision']}", status=403)
    for denied in ("admin", "coordinator", "approver", "credentialer", "staff"):
        h.get(denied, "/api/operations", status=403)
    for denied in ("staff", "credentialer", "auditor"):
        h.get(denied, "/api/jobs", status=403)
    with TestClient(h.app, base_url=h.settings.public_origin) as anonymous:
        assert anonymous.get("/api/jobs").status_code == 401
        assert anonymous.get("/api/operations").status_code == 401
