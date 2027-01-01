"""Independent QA verification of payload-free failed job diagnostics and privacy boundaries."""
from datetime import date, datetime, timedelta, timezone
import json
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.auth import PASSWORDS
from apps.api.db import transaction
from apps.api.settings import new_department_session_limits
from apps.api.version import __version__
from apps.worker import main as worker
from .clock_support import freeze_clock
from .conftest import TEST_PASSWORD
from .test_exports_inbox_notifications_sql_speed import capture_sql

NOW = datetime(2026, 11, 15, 10, 0, tzinfo=timezone.utc)

ALLOWLISTED_FAILED_JOB_KEYS = {
    "id",
    "kind",
    "status",
    "error_code",
    "attempts",
    "worker_id",
    "release",
    "created_at",
    "started_at",
    "completed_at",
    "attempt_history",
}

ALLOWLISTED_ATTEMPT_HISTORY_KEYS = {
    "attempt",
    "worker_id",
    "release",
    "started_at",
    "completed_at",
    "status",
    "error_code",
}

FORBIDDEN_PAYLOAD_KEYS = {
    "payload",
    "payload_json",
    "input_snapshot",
    "result",
    "result_summary",
    "progress",
    "error_detail",
    "read_metadata",
    "workspace_id",
    "requested_by",
}


def _walk_strings(value):
    """Yield every string key and value inside a JSON-compatible structure."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _walk_strings(key)
            yield from _walk_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _walk_strings(item)


def _assert_no_sentinels(payload, sentinels):
    serialised = json.dumps(payload, sort_keys=True)
    strings = list(_walk_strings(payload))
    for marker in sentinels:
        assert marker not in serialised, f"Sentinel {marker!r} leaked in serialised response"
        assert all(marker not in text for text in strings), f"Sentinel {marker!r} leaked in structured field"


def _create_department_with_actors(db, organisation_id, dept_name, prefix, roles=("operator", "auditor")):
    dept = m.Department(
        organisation_id=organisation_id,
        name=dept_name,
        **new_department_session_limits(),
    )
    db.add(dept)
    db.flush()
    password_hash = PASSWORDS.hash(TEST_PASSWORD)
    subjects = {}
    for role in roles:
        subject = f"{prefix}_{role}"
        identity = m.Identity(
            issuer="local-development",
            subject=subject,
            display_name=f"Synthetic {subject}",
            password_hash=password_hash,
        )
        db.add(identity)
        db.flush()
        db.add(m.RoleBinding(
            identity_id=identity.id,
            department_id=dept.id,
            role=role,
            starts_on=date(2020, 1, 1),
        ))
        subjects[role] = (subject, identity.id)
    db.flush()
    return dept, subjects


def _create_workspace(db, dept_id, actor_id, name="Synthetic rota"):
    ws = m.Workspace(
        department_id=dept_id,
        name=name,
        starts_on=NOW.date(),
        ends_on=(NOW + timedelta(days=7)).date(),
        created_by=actor_id,
        last_edited_by=actor_id,
    )
    db.add(ws)
    db.flush()
    return ws


def test_synthetic_worker_failure_traces_job_state_and_preserves_attempt_build(h, monkeypatch):
    """A job failing through worker.process_one traces to job state and preserves the build that failed it."""
    w = h.workspace()
    h.client("operator")
    h.client("auditor")

    # Build A processes the failing jobs.
    commit_a = "1122334455667788"
    digest_a = "ghcr.io/example-org/rota@sha256:" + "1a" * 32
    monkeypatch.setenv("ROTA_BUILD_COMMIT", commit_a)
    monkeypatch.setenv("ROTA_BUILD_DATE", "2026-11-01T09:30:00Z")
    monkeypatch.setenv("ROTA_IMAGE_DIGEST", digest_a)
    worker._beat.clear()
    worker.heartbeat(h.app.state.engine)

    exception_sentinel = "SYNTH_EXCEPTION_SECRET_MARKER_ALPHA"
    assignment_sentinel = "SYNTH_ASSIGNMENT_WORKER_MARKER_BETA"

    with transaction(h.app.state.engine, write=True) as db:
        dept = h.seed["department_id"]
        stale_job = m.Job(
            department_id=dept,
            kind="validation",
            workspace_id=w["id"],
            requested_by=h.seed["identities"]["coordinator"],
            status="queued",
            input_fingerprint="1" * 64,
            input_snapshot={
                "validation_basis": "current",
                "workspace": {"id": w["id"], "content_revision": -1},
                "assignments": [{"person": assignment_sentinel, "shift": "night"}],
            },
        )
        db.add(stale_job)
        db.flush()
        stale_job_id = stale_job.id

    # Execute through the real worker pass; stale content_revision causes STALE_INPUTS failure.
    worker.process_one(h.app.state.engine, kinds=("validation",))

    # Second synthetic failure: an unhandled runtime error whose message contains a sentinel.
    with transaction(h.app.state.engine, write=True) as db:
        crash_job = m.Job(
            department_id=h.seed["department_id"],
            kind="validation",
            workspace_id=w["id"],
            requested_by=h.seed["identities"]["coordinator"],
            status="queued",
            input_fingerprint="2" * 64,
            input_snapshot={
                "validation_basis": "current",
                "workspace": {"id": w["id"], "content_revision": w["content_revision"]},
                "assignments": [{"person": assignment_sentinel}],
            },
        )
        db.add(crash_job)
        db.flush()
        crash_job_id = crash_job.id

    def _boom(*_args, **_kwargs):
        raise RuntimeError(f"synthetic crash carrying {exception_sentinel}")

    monkeypatch.setattr("apps.api.services.planning.revalidate", _boom)
    worker.process_one(h.app.state.engine, kinds=("validation",))

    # Simulate a later rollout to Build B on the same API and worker.
    commit_b = "8877665544332211"
    digest_b = "ghcr.io/example-org/rota@sha256:" + "2b" * 32
    monkeypatch.setenv("ROTA_BUILD_COMMIT", commit_b)
    monkeypatch.setenv("ROTA_BUILD_DATE", "2026-11-02T14:00:00Z")
    monkeypatch.setenv("ROTA_IMAGE_DIGEST", digest_b)
    worker._beat.clear()
    worker.heartbeat(h.app.state.engine)

    expected_release_a = f"{__version__}+{commit_a[:7]}"
    expected_release_b = f"{__version__}+{commit_b[:7]}"

    for role in ("operator", "auditor"):
        response = h.get(role, "/api/operations")
        assert response["build"] == {
            "version": __version__,
            "commit": commit_b[:7],
            "build_date": "2026-11-02T14:00:00Z",
            "image_digest": "sha256:" + "2b" * 6,
            "release": expected_release_b,
        }
        assert response["metrics"]["worker_liveness"] == "running"
        assert response["metrics"]["worker_id"] == worker.WORKER_ID
        assert response["metrics"]["worker_release"] == expected_release_b
        assert response["metrics"]["job_states"]["failed"] == 2

        by_id = {row["id"]: row for row in response["failed_jobs"]}
        assert set(by_id) == {stale_job_id, crash_job_id}
        for job_id, expected_code in ((stale_job_id, "STALE_INPUTS"), (crash_job_id, "RuntimeError")):
            entry = by_id[job_id]
            assert set(entry) == ALLOWLISTED_FAILED_JOB_KEYS
            assert isinstance(entry["attempt_history"], list) and len(entry["attempt_history"]) == 1
            assert set(entry["attempt_history"][0]) == ALLOWLISTED_ATTEMPT_HISTORY_KEYS
            assert FORBIDDEN_PAYLOAD_KEYS.isdisjoint(entry["attempt_history"][0].keys())
            assert entry["kind"] == "validation"
            assert entry["status"] == "failed"
            assert entry["error_code"] == expected_code
            assert entry["attempts"] == 1
            assert entry["worker_id"] == worker.WORKER_ID
            assert entry["release"] == expected_release_a
            assert entry["created_at"] is not None
            assert entry["started_at"] is not None
            assert entry["completed_at"] is not None

        _assert_no_sentinels(response, (exception_sentinel, assignment_sentinel))

    # Existing read-only health and about endpoints stay consistent with Build B and leak nothing.
    with TestClient(h.app, base_url=h.settings.public_origin) as public:
        live = public.get("/health/live")
        assert live.status_code == 200
        live_body = live.json()
        assert live_body["status"] == "alive"
        assert live_body["version"] == __version__
        assert live_body["release"] == expected_release_b
        _assert_no_sentinels(live_body, (exception_sentinel, assignment_sentinel))

        ready = public.get("/health/ready")
        assert ready.status_code == 200
        assert ready.json()["status"] == "ready"

        service_ready = public.get("/health/service")
        assert service_ready.status_code == 200
        assert service_ready.json()["status"] == "ready"

    about = h.get("operator", "/api/about")
    assert about["release"] == expected_release_b
    assert about["worker"]["release"] == expected_release_b
    _assert_no_sentinels(about, (exception_sentinel, assignment_sentinel))


def test_missing_or_blank_worker_and_build_fields_are_labelled_unknown(h, monkeypatch):
    """Missing, stale, or whitespace-only worker/build/error fields are explicitly labelled 'unknown'."""
    freeze_clock(monkeypatch, lambda: NOW)
    w = h.workspace()
    h.client("operator")

    # Case 1: unset build env vars and no worker heartbeat at all.
    monkeypatch.delenv("ROTA_BUILD_COMMIT", raising=False)
    monkeypatch.delenv("ROTA_BUILD_DATE", raising=False)
    monkeypatch.delenv("ROTA_IMAGE_DIGEST", raising=False)

    with transaction(h.app.state.engine, write=True) as db:
        dept = h.seed["department_id"]
        none_fields = m.Job(
            department_id=dept,
            kind="validation",
            workspace_id=w["id"],
            requested_by=h.seed["identities"]["coordinator"],
            status="failed",
            error_code=None,
            worker_id=None,
            input_fingerprint="3" * 64,
            input_snapshot={"payload": "SYNTH_BLANK_CASE_PAYLOAD"},
            completed_at=NOW,
        )
        blank_fields = m.Job(
            department_id=dept,
            kind="generation",
            workspace_id=w["id"],
            requested_by=h.seed["identities"]["coordinator"],
            status="failed",
            error_code="   ",
            worker_id="   ",
            read_metadata={"worker_release": "   "},
            input_fingerprint="4" * 64,
            input_snapshot={"payload": "SYNTH_BLANK_CASE_PAYLOAD"},
            completed_at=NOW - timedelta(seconds=5),
        )
        no_heartbeat_worker = m.Job(
            department_id=dept,
            kind="feasibility",
            workspace_id=w["id"],
            requested_by=h.seed["identities"]["coordinator"],
            status="failed",
            error_code="WORKER_LEASE_EXPIRED",
            worker_id="ephemeral-worker-node",
            input_fingerprint="5" * 64,
            input_snapshot={"payload": "SYNTH_BLANK_CASE_PAYLOAD"},
            completed_at=NOW - timedelta(seconds=10),
        )
        db.add_all([none_fields, blank_fields, no_heartbeat_worker])
        db.flush()
        none_id, blank_id, no_hb_id = none_fields.id, blank_fields.id, no_heartbeat_worker.id

    response = h.get("operator", "/api/operations")
    assert response["build"] == {
        "version": __version__,
        "commit": "unknown",
        "build_date": "unknown",
        "image_digest": "unknown",
        "release": __version__,
    }
    assert response["metrics"]["worker_liveness"] == "never_seen"
    assert response["metrics"]["worker_id"] == "unknown"
    assert response["metrics"]["worker_release"] == "unknown"

    by_id = {row["id"]: row for row in response["failed_jobs"]}
    for job_id in (none_id, blank_id):
        assert by_id[job_id]["worker_id"] == "unknown"
        assert by_id[job_id]["release"] == "unknown"
        assert by_id[job_id]["error_code"] == "unknown"
    assert by_id[no_hb_id]["worker_id"] == "ephemeral-worker-node"
    assert by_id[no_hb_id]["release"] == "unknown"
    assert by_id[no_hb_id]["error_code"] == "WORKER_LEASE_EXPIRED"

    # Case 2: whitespace-only build env vars and a stale heartbeat.
    monkeypatch.setenv("ROTA_BUILD_COMMIT", "   ")
    monkeypatch.setenv("ROTA_BUILD_DATE", "   ")
    monkeypatch.setenv("ROTA_IMAGE_DIGEST", "   ")
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.WorkerHeartbeat(
            worker_id="stale-worker-node",
            started_at=NOW - timedelta(hours=3),
            last_seen_at=NOW - timedelta(hours=2),
            passes=1,
            release=f"{__version__}+abcdef0",
        ))
    stale_response = h.get("operator", "/api/operations")
    assert stale_response["build"]["commit"] == "unknown"
    assert stale_response["build"]["build_date"] == "unknown"
    assert stale_response["build"]["image_digest"] == "unknown"
    assert stale_response["metrics"]["worker_liveness"] == "not_responding"
    assert stale_response["metrics"]["worker_id"] == "unknown"
    assert stale_response["metrics"]["worker_release"] == "unknown"

    # Case 3: fresh heartbeat with blank release string must still report 'unknown'.
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.WorkerHeartbeat(
            worker_id="blank-release-worker",
            started_at=NOW - timedelta(seconds=10),
            last_seen_at=NOW,
            passes=1,
            release="   ",
        ))
    blank_hb_response = h.get("operator", "/api/operations")
    assert blank_hb_response["metrics"]["worker_liveness"] == "running"
    assert blank_hb_response["metrics"]["worker_id"] == "blank-release-worker"
    assert blank_hb_response["metrics"]["worker_release"] == "unknown"

    for payload in (response, stale_response, blank_hb_response):
        for field in ("version", "commit", "build_date", "image_digest", "release"):
            assert payload["build"][field] not in (None, "")
        assert payload["metrics"]["worker_id"] not in (None, "")
        assert payload["metrics"]["worker_release"] not in (None, "")
        for entry in payload["failed_jobs"]:
            for field in ("worker_id", "release", "error_code"):
                assert entry[field] not in (None, "")


@pytest.mark.parametrize("role", ["staff", "coordinator", "approver", "admin", "credentialer"])
def test_non_operations_roles_cannot_read_failed_job_diagnostics(h, role):
    h.get(role, "/api/operations", status=403)


@pytest.mark.parametrize("worker", ["current", "earlier"])
@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_operator_jobs_revalidate_only_displayed_worker_releases(h, worker):
    """Legacy jobs and attempts can change their displayed build without a job write."""
    workspace = h.workspace()
    client = h.client("operator")
    with transaction(h.app.state.engine, write=True) as db:
        for name in ("current", "earlier", "recorded", "other-page", "hidden"):
            db.add(m.WorkerHeartbeat(worker_id=name, release="first", started_at=NOW, last_seen_at=NOW))
        for index, name in enumerate(("current", "other-page", "hidden")):
            db.add(m.Job(
                id=f"job-{name}", department_id=h.seed["department_id"], workspace_id=workspace["id"],
                requested_by=h.seed["identities"]["coordinator"], kind="merge_preview" if name == "hidden" else "validation",
                status="failed", worker_id=name, input_fingerprint="synthetic", input_snapshot={"private": "snapshot"},
                created_at=NOW + timedelta(minutes=index), attempts=3,
                read_metadata={"attempt_history": [
                    {"attempt": 1, "worker_id": "earlier"},
                    {"attempt": 2, "worker_id": "recorded", "release": "saved"},
                ]} if name == "current" else {},
            ))

    path = f"/api/jobs?workspace_id={workspace['id']}&status=failed&limit=1"
    second = path + "&offset=1"
    first_page = client.get(path)
    assert first_page.json()["has_more"] and first_page.json()["jobs"][0]["id"] == "job-other-page"
    before = client.get(second)
    job, = before.json()["jobs"]
    assert not before.json()["has_more"] and job["id"] == "job-current"
    assert job["release"] == "first"
    assert [item["release"] for item in job["attempt_history"]] == ["first", "saved"]
    known = {"If-None-Match": before.headers["etag"]}
    assert h.client("staff").get(second, headers=known).status_code == 403
    assert client.get(second + "&undo_revision=1", headers=known).status_code == 403
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.WorkerHeartbeat, worker).last_seen_at = NOW + timedelta(seconds=1)
        for name in ("recorded", "hidden", "other-page"):
            db.get(m.WorkerHeartbeat, name).release = "unrelated"
    cached = client.get(second, headers=known)
    assert (cached.status_code, cached.content, cached.headers["etag"]) == (304, b"", before.headers["etag"])

    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.WorkerHeartbeat, worker).release = "second"
    fresh = client.get(second)
    updated, = fresh.json()["jobs"]
    assert updated["release"] == ("second" if worker == "current" else "first")
    assert [item["release"] for item in updated["attempt_history"]] == [
        "second" if worker == "earlier" else "first", "saved"]
    with capture_sql(h.app.state.engine) as statements:
        changed = client.get(second, headers=known)
    assert changed.status_code == 200
    assert changed.json() == fresh.json()
    assert changed.headers["etag"] == fresh.headers["etag"] != before.headers["etag"]
    assert sum("FROM worker_heartbeats" in sql for sql in statements) == 1
    page_sql, = [sql for sql in statements if "FROM jobs" in sql]
    assert all(f"jobs.{field}" not in page_sql for field in ("input_snapshot", "result", "progress"))
    assert client.get(second, headers={"If-None-Match": changed.headers["etag"]}).status_code == 304
    more = client.get(path, headers={"If-None-Match": first_page.headers["etag"]})
    assert more.status_code == 200 and more.json()["jobs"][0]["release"] == "unrelated"

    # Only the lookahead row leaves the filter. The displayed row stays exactly the same.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Job, "job-current").status = "cancelled"
    last = client.get(path, headers={"If-None-Match": more.headers["etag"]})
    assert last.status_code == 200 and last.json() == {**more.json(), "has_more": False}


def test_operator_job_history_extracts_metadata_only_for_the_page_and_lookahead(h):
    """Tied creation times require insertion order even when paging past many retained attempts."""
    from contextlib import closing
    import sqlite3
    from types import SimpleNamespace

    from sqlalchemy import create_engine, insert
    from sqlalchemy.pool import NullPool

    from apps.api.services.job_slots import CHECK_NOT_STARTED, reported_job_status
    from apps.api.services.operations import operator_job_history

    workspace = h.workspace()
    actor = SimpleNamespace(department_id=h.seed["department_id"], identity_id=h.seed["identities"]["operator"])
    with transaction(h.app.state.engine, write=True) as db:
        rows = [
            dict(id=f"job-{i}", department_id=actor.department_id, workspace_id=workspace["id"],
                 requested_by=actor.identity_id, kind="validation", status="failed" if i else "queued", created_at=NOW,
                 input_fingerprint="synthetic", input_snapshot={}, read_metadata={"worker_release": f"build-{i}"})
            for i in range(512)
        ]
        db.execute(insert(m.Job), rows[:1])
        # A newly analysed department can grow before SQLite next refreshes its statistics.
        db.connection().exec_driver_sql("ANALYZE jobs")
        db.execute(insert(m.Job), rows[1:])

    # Count actual SQLite field extractions on a disposable connection, independent of timing.
    reads = set()
    engine = create_engine(h.app.state.engine.url, poolclass=NullPool)
    with closing(sqlite3.connect(":memory:")) as plain, transaction(engine) as db:
        def extract(source, path):
            reads.add(source)
            return plain.execute("SELECT json_extract(?, ?)", (source, path)).fetchone()[0]

        raw = db.connection().connection.driver_connection
        raw.create_function("json_extract", 2, extract, deterministic=True)
        status = reported_job_status(db, NOW + timedelta(days=1))

        def page(offset, limit):
            reads.clear()
            steps = []
            raw.set_progress_handler(lambda: steps.append(1), 100)
            try:
                jobs, more = operator_job_history(db, actor, status, status="failed", offset=offset, limit=limit)
            finally:
                raw.set_progress_handler(None, 0)
            assert len(jobs) <= len(reads) <= limit + 1
            return jobs, more, len(steps)

        jobs, more, small = page(504, 2)
        assert more and [job["release"] for job in jobs] == ["build-7", "build-6"]
        jobs, more, full = page(412, 100)
        assert not more and [job["id"] for job in jobs] == [f"job-{i}" for i in reversed(range(100))]
        assert jobs[-1]["error_code"] == CHECK_NOT_STARTED
        # A wider page adds projection work, but must not multiply the cost of scanning the history.
        assert 0 < full < 4 * small


def test_unauthenticated_and_cross_tenant_callers_cannot_access_foreign_failed_jobs(h):
    """Unauthenticated callers get 401; sibling-department and cross-org operators never see foreign failed jobs."""
    w = h.workspace()

    with TestClient(h.app, base_url=h.settings.public_origin) as anonymous:
        assert anonymous.get("/api/operations").status_code == 401

    primary_err = "PRIMARY_DEPT_SYNTH_ERR"
    sibling_err = "SIBLING_DEPT_SYNTH_ERR"
    other_org_err = "OTHER_ORG_SYNTH_ERR"

    with transaction(h.app.state.engine, write=True) as db:
        primary_dept_id = h.seed["department_id"]
        primary_org_id = db.get(m.Department, primary_dept_id).organisation_id

        # Seed a failed job in the primary department.
        primary_job = m.Job(
            department_id=primary_dept_id,
            kind="validation",
            workspace_id=w["id"],
            requested_by=h.seed["identities"]["coordinator"],
            status="failed",
            error_code=primary_err,
            worker_id="primary-worker-tag",
            input_fingerprint="6" * 64,
            input_snapshot={"secret": "SYNTH_PRIMARY_SECRET"},
            completed_at=NOW,
        )
        db.add(primary_job)

        # Sibling department inside the same organisation.
        sibling_dept, sibling_actors = _create_department_with_actors(
            db, primary_org_id, "Synthetic sibling department", "sibling"
        )
        sibling_ws = _create_workspace(db, sibling_dept.id, sibling_actors["operator"][1], "Sibling rota")
        sibling_job = m.Job(
            department_id=sibling_dept.id,
            kind="generation",
            workspace_id=sibling_ws.id,
            requested_by=sibling_actors["operator"][1],
            status="failed",
            error_code=sibling_err,
            worker_id="sibling-worker-tag",
            input_fingerprint="7" * 64,
            input_snapshot={"secret": "SYNTH_SIBLING_SECRET"},
            completed_at=NOW,
        )
        db.add(sibling_job)

        # Separate organisation with its own department and actors.
        other_org = m.Organisation(name="Synthetic second organisation", timezone="UTC", week_start=1)
        db.add(other_org)
        db.flush()
        other_dept, other_actors = _create_department_with_actors(
            db, other_org.id, "Synthetic second org department", "otherorg"
        )
        other_ws = _create_workspace(db, other_dept.id, other_actors["operator"][1], "Other org rota")
        other_job = m.Job(
            department_id=other_dept.id,
            kind="feasibility",
            workspace_id=other_ws.id,
            requested_by=other_actors["operator"][1],
            status="failed",
            error_code=other_org_err,
            worker_id="otherorg-worker-tag",
            input_fingerprint="8" * 64,
            input_snapshot={"secret": "SYNTH_OTHER_ORG_SECRET"},
            completed_at=NOW,
        )
        db.add(other_job)
        db.flush()
        primary_job_id, sibling_job_id, other_job_id = primary_job.id, sibling_job.id, other_job.id

    path = "/api/jobs?status=failed"
    primary = h.client("operator").get(path)
    assert [job["id"] for job in primary.json()["jobs"]] == [primary_job_id]
    known = {"If-None-Match": primary.headers["etag"]}
    for actors, foreign_job, workspace in (
        (sibling_actors, sibling_job_id, sibling_ws), (other_actors, other_job_id, other_ws)
    ):
        foreign = h.client(actors["operator"][0]).get(path, headers=known)
        assert foreign.status_code == 200
        assert [job["id"] for job in foreign.json()["jobs"]] == [foreign_job]
        assert h.client("operator").get(f"{path}&workspace_id={workspace.id}", headers=known).status_code == 404

    # Primary department operator/auditor see only primary_job.
    for role in ("operator", "auditor"):
        body = h.get(role, "/api/operations")
        assert [row["id"] for row in body["failed_jobs"]] == [primary_job_id]
        assert body["metrics"]["job_states"]["failed"] == 1
        _assert_no_sentinels(body, (
            sibling_job_id, sibling_err, "sibling-worker-tag", "SYNTH_SIBLING_SECRET",
            other_job_id, other_org_err, "otherorg-worker-tag", "SYNTH_OTHER_ORG_SECRET",
            "SYNTH_PRIMARY_SECRET",
        ))

    # Sibling department operator/auditor see only sibling_job.
    for role in ("operator", "auditor"):
        body = h.get(sibling_actors[role][0], "/api/operations")
        assert [row["id"] for row in body["failed_jobs"]] == [sibling_job_id]
        assert body["metrics"]["job_states"]["failed"] == 1
        _assert_no_sentinels(body, (
            primary_job_id, primary_err, "primary-worker-tag", "SYNTH_PRIMARY_SECRET",
            other_job_id, other_org_err, "otherorg-worker-tag", "SYNTH_OTHER_ORG_SECRET",
            "SYNTH_SIBLING_SECRET",
        ))

    # Second organisation operator/auditor see only other_job.
    for role in ("operator", "auditor"):
        body = h.get(other_actors[role][0], "/api/operations")
        assert [row["id"] for row in body["failed_jobs"]] == [other_job_id]
        assert body["metrics"]["job_states"]["failed"] == 1
        _assert_no_sentinels(body, (
            primary_job_id, primary_err, "primary-worker-tag", "SYNTH_PRIMARY_SECRET",
            sibling_job_id, sibling_err, "sibling-worker-tag", "SYNTH_SIBLING_SECRET",
            "SYNTH_OTHER_ORG_SECRET",
        ))


def test_failed_job_diagnostics_strip_assignments_credentials_and_raw_payloads(h, monkeypatch):
    """Distinctive synthetic sentinels in snapshots, results, error details, progress, and outbox payloads never leak."""
    w = h.workspace()
    h.client("operator")
    h.client("auditor")

    sentinels = (
        "SYNTH_ASSIGNMENT_PERSON_ALPHA",
        "SYNTH_ASSIGNMENT_SHIFT_BETA",
        "SYNTH_CREDENTIAL_BEARER_GAMMA",
        "SYNTH_CREDENTIAL_APIKEY_DELTA",
        "SYNTH_RAW_SNAPSHOT_EPSILON",
        "SYNTH_RESULT_PAYLOAD_ZETA",
        "SYNTH_ERROR_DETAIL_ETA",
        "SYNTH_PROGRESS_SOLUTION_THETA",
        "SYNTH_OUTBOX_PAYLOAD_IOTA",
        "SYNTH_IMPORT_FILENAME_KAPPA",
        "SYNTH_IMPORT_ROW_LAMBDA",
    )

    with transaction(h.app.state.engine, write=True) as db:
        dept = h.seed["department_id"]
        queued = m.Job(
            department_id=dept,
            kind="validation",
            workspace_id=w["id"],
            requested_by=h.seed["identities"]["coordinator"],
            status="queued",
            input_fingerprint="9" * 64,
            input_snapshot={
                "assignments": [{"person": sentinels[0], "shift": sentinels[1]}],
                "credentials": {"authorization": f"Bearer {sentinels[2]}", "api_key": sentinels[3]},
                "raw_payload": sentinels[4],
            },
        )
        db.add(queued)
        db.add(m.Outbox(
            department_id=dept,
            event_key=str(uuid.uuid4()),
            kind="request",
            state="failed",
            last_error="SyntheticOutboxError",
            payload={"private_payload": sentinels[8], "bearer": sentinels[2]},
            created_at=NOW,
            next_attempt_at=NOW,
        ))
        db.add(m.ImportBatch(
            department_id=dept,
            workspace_id=w["id"],
            source_name=sentinels[9],
            source_hash="a" * 64,
            rows=[{"person": sentinels[0], "secret": sentinels[10]}],
            created_by=h.seed["identities"]["coordinator"],
            workspace_revision=w["revision"],
            created_at=NOW,
        ))
        db.flush()
        job_id = queued.id

    with transaction(h.app.state.engine, write=True) as db:
        claim = worker.claim_job(db, kinds=("validation",))
        assert claim is not None and claim["id"] == job_id
    with transaction(h.app.state.engine, write=True) as db:
        assert worker.finish_job(
            db,
            claim,
            {"result_data": sentinels[5], "assignments": [sentinels[0]]},
            "SYNTHETIC_PRIVACY_CHECK",
            progress={"stage": "checking", "solution": {"pairs": [sentinels[7]]}},
            error_detail={"message": sentinels[6], "token": sentinels[2]},
        )

    for role in ("operator", "auditor"):
        ops = h.get(role, "/api/operations")
        _assert_no_sentinels(ops, sentinels)
        assert len(ops["failed_jobs"]) == 1
        entry = ops["failed_jobs"][0]
        assert entry["id"] == job_id
        assert set(entry) == ALLOWLISTED_FAILED_JOB_KEYS
        assert FORBIDDEN_PAYLOAD_KEYS.isdisjoint(entry.keys())
        assert isinstance(entry["attempt_history"], list) and len(entry["attempt_history"]) == 1
        assert set(entry["attempt_history"][0]) == ALLOWLISTED_ATTEMPT_HISTORY_KEYS
        assert FORBIDDEN_PAYLOAD_KEYS.isdisjoint(entry["attempt_history"][0].keys())
        for event in ops["outbox"]:
            assert "payload" not in event
            assert "payload_json" not in event

    about = h.get("operator", "/api/about")
    _assert_no_sentinels(about, sentinels)
    with TestClient(h.app, base_url=h.settings.public_origin) as public:
        for path in ("/health/live", "/health/ready"):
            res = public.get(path)
            assert res.status_code == 200
            _assert_no_sentinels(res.json(), sentinels)


def test_operations_and_health_checks_are_strictly_read_only(h, monkeypatch):
    """Reading /api/operations and health endpoints does not mutate job, outbox, audit, or heartbeat state."""
    w = h.workspace()
    h.client("operator")
    h.client("auditor")

    worker._beat.clear()
    worker.heartbeat(h.app.state.engine)

    with transaction(h.app.state.engine, write=True) as db:
        dept = h.seed["department_id"]
        failed_job = m.Job(
            department_id=dept,
            kind="validation",
            workspace_id=w["id"],
            requested_by=h.seed["identities"]["coordinator"],
            status="failed",
            error_code="SYNTH_RO_CHECK",
            attempts=2,
            worker_id=worker.WORKER_ID,
            read_metadata={"worker_release": f"{__version__}+1234567"},
            input_fingerprint="b" * 64,
            input_snapshot={"raw": "SYNTH_RO_SNAPSHOT"},
            result={"status": "failed"},
            created_at=NOW - timedelta(minutes=2),
            started_at=NOW - timedelta(minutes=1),
            completed_at=NOW,
        )
        failed_outbox = m.Outbox(
            department_id=dept,
            event_key=str(uuid.uuid4()),
            kind="request",
            state="failed",
            attempts=5,
            last_error="SyntheticError",
            payload={"raw": "SYNTH_RO_OUTBOX"},
            created_at=NOW - timedelta(minutes=1),
            next_attempt_at=NOW,
        )
        db.add_all([failed_job, failed_outbox])
        db.flush()
        job_id, outbox_id = failed_job.id, failed_outbox.id

    def _snapshot():
        with transaction(h.app.state.engine) as db:
            counts = {
                cls.__tablename__: db.scalar(select(func.count()).select_from(cls))
                for cls in (m.AuditEvent, m.CommandReceipt, m.Outbox, m.Job, m.WorkerHeartbeat)
            }
            job = db.get(m.Job, job_id)
            outbox_row = db.get(m.Outbox, outbox_id)
            job_state = (
                job.status,
                job.revision,
                job.attempts,
                job.error_code,
                job.worker_id,
                job.read_metadata,
                job.result,
                job.input_snapshot,
                job.completed_at,
            )
            outbox_state = (
                outbox_row.state,
                outbox_row.revision,
                outbox_row.attempts,
                outbox_row.last_error,
                outbox_row.payload,
            )
            return counts, job_state, outbox_state

    before = _snapshot()

    h.get("operator", "/api/operations")
    h.get("operator", "/api/operations?state=failed")
    h.get("auditor", "/api/operations")
    h.get("operator", "/api/about")
    with TestClient(h.app, base_url=h.settings.public_origin) as public:
        assert public.get("/health/live").status_code == 200
        assert public.get("/health/ready").status_code == 200
        assert public.get("/health/service").status_code == 200

    after = _snapshot()
    assert before == after
