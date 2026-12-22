"""ShiftEZ Console: the platform operator reads operational metadata of every organisation, and never its content.

Refs #3659 and #3660. Two synthetic organisations hold a marker in every private column the console could reach. The
tests check who is admitted, what is returned (the exact keys) and what is even selected from the database.
"""
from datetime import date, timedelta
import json
import re
from typing import get_args

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.auth import PASSWORDS
from apps.api.db import record_fault, transaction
from apps.api.version import build
from packages.contracts import schemas as s
from packages.contracts.audit import AUDIT_ACTION_CATALOGUE
from packages.domain.worker_contract import JOB_STATES, OUTBOX_STATES
from .conftest import TEST_PASSWORD
from .governance_support import identity
from .test_organisation_isolation import second_organisation
from .test_postgres_roles import runtime  # noqa: F401 (the production-shaped role harness)

MISSING = "00000000-0000-4000-8000-000000000000"
SLOW_RELEASE, OTHER_RELEASE = "0.1.2+slowbld", "0.1.2+otherbd"
PRIVATE = {name: f"PRIVATE-{name}-MARKER" for name in (
    "workspace", "reason", "detail", "outbox", "outbox_error", "outbox_key", "monitor", "snapshot", "result", "progress",
    "error_text", "source_note")}
ACCOUNT_HASH, PEER_HASH, LOGIN_SESSION = "a1" * 32, "b2" * 32, "c3c3c3c3-0000-4000-8000-000000000000"
# Every column of the tables the console reads that must not even be selected.
PRIVATE_COLUMNS = (
    "audit_events.reason", "audit_events.detail", "audit_events.actor_id", "audit_events.target_id",
    "outbox.payload", "outbox.last_error", "outbox.event_key", "monitor_incidents.raw_payload", "monitor_incidents.event_key",
    "jobs.input_snapshot", "jobs.result", "jobs.progress", "jobs.requested_by", "jobs.resume_state",
    "auth_login_events.account_hash", "auth_login_events.peer_hash", "auth_login_events.session_id",
    "auth_login_events.correlation_id", "departments.name", "workspaces.name", "people.display_name",
)
ROUTES = ("/api/console/overview", "/api/console/jobs", "/api/console/config-revisions", "/api/console/incidents")
OTHER_ROLES = tuple(role for role in s.ROLE_NAMES if role != "operator")


def add_scope(db, department_id, actor_id, now, release):
    """One department's jobs, revisions, notifications and incidents, each carrying a private marker."""
    workspace = m.Workspace(department_id=department_id, name=PRIVATE["workspace"], starts_on=date(2026, 10, 4),
                            ends_on=date(2026, 10, 11), created_by=actor_id, last_edited_by=actor_id)
    db.add(workspace); db.flush()
    common = {"department_id": department_id, "workspace_id": workspace.id, "requested_by": actor_id,
              "input_fingerprint": "f" * 64, "input_snapshot": {"note": PRIVATE["snapshot"]}}
    created = now - timedelta(hours=2)
    slow = m.Job(kind="generation", status="succeeded", attempts=2, worker_id="synthetic-worker-1", created_at=created,
                 started_at=created + timedelta(seconds=90), completed_at=created + timedelta(seconds=690, milliseconds=250),
                 result={"note": PRIVATE["result"]}, progress={"note": PRIVATE["progress"]},
                 read_metadata={"worker_release": release, "note": PRIVATE["result"], "attempt_history": [
                     {"attempt": 1, "worker_id": "synthetic-worker-0", "release": "0.1.1", "status": "lease_expired",
                      "started_at": (created + timedelta(seconds=5)).isoformat(), "completed_at": PRIVATE["error_text"],
                      "error_code": "WORKER_LEASE_EXPIRED", "note": PRIVATE["detail"]},
                     {"attempt": 2, "worker_id": "synthetic-worker-1", "release": release, "status": "succeeded",
                      "started_at": (created + timedelta(seconds=90)).isoformat(),
                      "completed_at": (created + timedelta(seconds=690)).isoformat(),
                      "error_code": "Traceback: " + PRIVATE["error_text"]}]}, **common)
    failed = m.Job(kind="feasibility", status="failed", attempts=1, worker_id="synthetic-worker-1", error_code="INTERNAL_ERROR",
                   created_at=now - timedelta(hours=1), started_at=now - timedelta(minutes=59),
                   completed_at=now - timedelta(minutes=58), **common)
    old_failure = m.Job(kind="feasibility", status="failed", attempts=1, created_at=now - timedelta(days=3),
                        started_at=now - timedelta(days=3), completed_at=now - timedelta(days=3), **common)
    queued = m.Job(kind="generation", status="queued", created_at=now - timedelta(seconds=30), **common)
    db.add_all([slow, failed, old_failure, queued])

    def audit(action, at):
        row = m.AuditEvent(department_id=department_id, actor_id=actor_id, action=action, target_id=workspace.id,
                           reason=PRIVATE["reason"], detail={"note": PRIVATE["detail"]}, correlation_id="synthetic-correlation",
                           created_at=at)
        db.add(row); return row
    before = {"policy": audit("policy.activate", created - timedelta(minutes=10)),
              "score": audit("score.settings", created - timedelta(hours=23)),
              "flag": audit("feature_flag.update", created - timedelta(hours=20))}
    audit("policy.create", created - timedelta(hours=25))       # outside the trace window
    audit("policy.retire", created + timedelta(minutes=1))      # after the job
    audit("workspace.create", created - timedelta(minutes=5))   # not a configuration change
    audit("score_check.upload", created - timedelta(minutes=4))  # shares a prefix with score., not a setting
    audit("featureXflag.update", created - timedelta(minutes=3))  # what an unescaped LIKE would let in
    for state in ("queued", "failed"):
        db.add(m.Outbox(department_id=department_id, event_key=f"{PRIVATE['outbox_key']}-{state}-{department_id}", kind="announcement",
                        payload={"note": PRIVATE["outbox"]}, state=state, last_error=PRIVATE["outbox_error"],
                        next_attempt_at=now - timedelta(minutes=5)))
    for state, at in (("down", now - timedelta(hours=1)), ("up", now - timedelta(minutes=30)), ("down", now - timedelta(days=2))):
        db.add(m.MonitorIncident(department_id=department_id, source="synthetic-monitor", state=state, received_at=at,
                                 raw_payload={"note": PRIVATE["monitor"]}, event_key=f"{at.timestamp():.0f}{state}".ljust(64, "0")))
    db.flush()
    return {"slow": slow.id, "failed": failed.id, "old_failure": old_failure.id, "queued": queued.id,
            "workspace": workspace.id, "before": {name: row.id for name, row in before.items()}}


def build_world(h, owner):
    now = m.now()
    with transaction(owner, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
        h.seed["identities"].update(other["identities"])
        first = add_scope(db, h.seed["department_id"], h.seed["identities"]["coordinator"], now, SLOW_RELEASE)
        second = add_scope(db, other["department_id"], other["identities"]["b_coordinator"], now, OTHER_RELEASE)
        db.add_all([
            m.WorkerHeartbeat(worker_id="synthetic-worker-1", release=SLOW_RELEASE, started_at=now - timedelta(days=1),
                              last_seen_at=now, passes=7),
            m.WorkerHeartbeat(worker_id="synthetic-worker-0", release="0.1.1", started_at=now - timedelta(days=9),
                              last_seen_at=now - timedelta(days=2), passes=3)])
        for outcome, at in (("INVALID_LOGIN", now - timedelta(hours=1)), ("INVALID_LOGIN", now - timedelta(days=3)),
                            ("LOGIN_RATE_LIMIT", now - timedelta(days=2)), ("NOT_FOUND", now - timedelta(days=9))):
            db.add(m.AuthLoginEvent(account_hash=ACCOUNT_HASH, peer_hash=PEER_HASH, outcome=outcome, session_id=LOGIN_SESSION,
                                    correlation_id="login-correlation", created_at=at))
    h.first = {"organisation_id": h.seed["organisation_id"], "department_id": h.seed["department_id"], **first}
    h.second = {"organisation_id": other["organisation_id"], "department_id": other["department_id"], **second}
    return h


@pytest.fixture
def world(h):
    return build_world(h, h.app.state.engine)


def every_answer(h, role="operator"):
    paths = [*ROUTES, *(f"/api/console/jobs/{scope[name]}/trace" for scope in (h.first, h.second)
                        for name in ("slow", "failed", "queued"))]
    return {path: h.client(role).get(path) for path in paths}


def private_texts(h):
    """Every name, email and rota stored for either organisation, with the markers and hashes above."""
    texts = {*PRIVATE.values(), ACCOUNT_HASH, PEER_HASH, LOGIN_SESSION, "login-correlation", h.first["workspace"], h.second["workspace"]}
    with transaction(h.app.state.engine) as db:
        for column in (m.Person.display_name, m.Identity.display_name, m.Identity.password_hash, m.Account.username, m.Account.email,
                       m.Organisation.name, m.Department.name, m.Workspace.name, m.Policy.name, m.Service.name, m.Location.name,
                       m.AssignmentType.name, m.PersonContact.value, m.Workspace.id, m.Person.id, m.Identity.id):
            texts.update(value for value in db.scalars(select(column)) if value)
    assert len(texts) > 40, "the synthetic world holds too little to prove anything"
    return texts


def test_only_the_operator_role_is_admitted(world):
    h = world
    for role in OTHER_ROLES:
        if role not in h.seed["identities"] and role != "installation_admin":
            identity(h, role, [role])
    trace = f"/api/console/jobs/{h.first['slow']}/trace"
    for path in (*ROUTES, trace, f"/api/console/jobs/{MISSING}/trace", "/api/console/jobs?status=no-such-state"):
        for role in OTHER_ROLES:
            response = h.client(role).get(path)
            # The role is checked before a filter or a record, so a refusal says nothing about either.
            assert (response.status_code, response.json()["error"]["code"]) == (403, "FORBIDDEN"), (role, path)
        assert TestClient(h.app, base_url=h.settings.public_origin).get(path).status_code == 401, path
    for path in (*ROUTES, trace):
        assert h.client("operator").get(path).status_code == 200, path


@pytest.mark.parametrize("roles, admitted", [
    (("operator", "staff"), True), (("operator", "admin"), True), (("operator", "auditor"), True),
    (("admin", "auditor"), False), (("admin", "installation_admin"), False), (("auditor", "coordinator", "approver"), False),
    (tuple(role for role in s.ROLE_NAMES if role != "operator"), False),
])
def test_composite_roles_need_operator_among_them(world, roles, admitted):
    identity(world, "composite", roles)
    for path, response in every_answer(world, "composite").items():
        assert response.status_code == (200 if admitted else 403), (roles, path)


def test_an_expired_or_revoked_operator_grant_is_refused(world):
    ident = identity(world, "former", ["staff"])
    with transaction(world.app.state.engine, write=True) as db:
        scope = {"identity_id": ident, "department_id": world.seed["department_id"], "role": "operator"}
        db.add_all([m.RoleBinding(starts_on=date(2020, 1, 1), ends_on=date(2021, 1, 1), **scope),
                    m.RoleBinding(starts_on=date(2020, 1, 1), revoked=True, **scope)])
    assert {r.status_code for r in every_answer(world, "former").values()} == {403}


def test_overview_reports_release_workers_and_each_organisation(world):
    h = world
    record_fault("SYNTHETIC_FAULT", engine=h.app.state.engine)
    data = h.get("operator", "/api/console/overview")
    assert data["build"] == {key: build()[key] for key in ("version", "commit", "build_date", "image_digest", "release")}
    assert (data["environment"], data["database_backend"]) == ("test", h.app.state.engine.dialect.name)
    assert data["operational_faults"]["SYNTHETIC_FAULT"] == 1
    assert data["worker_state"]["worker_liveness"] == "running" and data["worker_state"]["workers_running"] == 1
    assert [(w["worker_id"], w["release"], w["passes"], w["fresh"]) for w in data["workers"]] == [
        ("synthetic-worker-1", SLOW_RELEASE, 7, True), ("synthetic-worker-0", "0.1.1", 3, False)]
    rows = {row["id"]: row for row in data["organisations"]}
    assert set(rows) == {h.first["organisation_id"], h.second["organisation_id"]}
    limits = {"interactive_limit": h.settings.worker_interactive_slots, "long_solve_limit": h.settings.worker_long_solve_slots,
              "cpu_cap": h.settings.worker_cpu_cap}
    assert rows[h.second["organisation_id"]] == {
        "id": h.second["organisation_id"], "timezone": "UTC", "department_count": 1, "active_jobs": 1, "failed_jobs_24h": 1,
        "outbox_due": 1, "outbox_failed": 1, "worker_slot_limits": limits}
    assert rows[h.first["organisation_id"]]["failed_jobs_24h"] == 1 and rows[h.first["organisation_id"]]["active_jobs"] >= 1
    assert set(data["job_states"]) == set(JOB_STATES) and set(data["outbox_states"]) == set(OUTBOX_STATES)
    assert data["job_states"]["failed"] == 4 and data["outbox_states"]["failed"] == 2
    assert data["incidents_24h"] == {"up": 2, "down": 2}


def test_jobs_filter_by_organisation_department_status_and_kind_and_page(world):
    h = world
    ids = lambda query: [job["id"] for job in h.get("operator", "/api/console/jobs?limit=100&" + query)["jobs"]]
    second = [h.second[name] for name in ("queued", "failed", "slow", "old_failure")]  # newest first
    assert ids("organisation_id=" + h.second["organisation_id"]) == second
    assert ids("department_id=" + h.second["department_id"]) == second
    # A department of another organisation matches nothing rather than widening the filter.
    assert ids(f"organisation_id={h.first['organisation_id']}&department_id={h.second['department_id']}") == []
    assert ids(f"organisation_id={h.second['organisation_id']}&status=failed") == [h.second["failed"], h.second["old_failure"]]
    assert ids(f"organisation_id={h.second['organisation_id']}&status=failed,queued&kind=generation") == [h.second["queued"]]
    assert {h.first["slow"], h.second["slow"]} <= set(ids(""))
    page = h.get("operator", f"/api/console/jobs?organisation_id={h.second['organisation_id']}&offset=1&limit=2")
    assert [job["id"] for job in page["jobs"]] == second[1:3]
    assert (page["offset"], page["limit"], page["has_more"]) == (1, 2, True)
    assert h.get("operator", f"/api/console/jobs?organisation_id={h.second['organisation_id']}&offset=3&limit=2")["has_more"] is False


@pytest.mark.parametrize("query", ["limit=0", "limit=101", "offset=-1", "offset=1000001", "organisation_id=nope", "status=lost", "kind=lost"])
def test_job_filters_outside_their_bounds_are_refused(world, query):
    assert world.client("operator").get("/api/console/jobs?" + query).status_code == 422


def test_a_slow_job_traces_to_its_release_and_the_configuration_change_before_it(world):
    h = world
    trace = h.get("operator", f"/api/console/jobs/{h.second['slow']}/trace")
    job = trace["job"]
    assert (job["organisation_id"], job["department_id"]) == (h.second["organisation_id"], h.second["department_id"])
    assert (job["release"], job["worker_id"]) == (OTHER_RELEASE, "synthetic-worker-1")
    assert (job["queue_delay_ms"], job["run_duration_ms"]) == (90_000, 600_250)
    assert [(a["attempt"], a["release"], a["status"], a["error_code"], a["completed_at"] is None) for a in job["attempt_history"]] == [
        (1, "0.1.1", "lease_expired", "WORKER_LEASE_EXPIRED", True), (2, OTHER_RELEASE, "succeeded", "unknown", False)]
    # This department's configuration changes of the day before, newest first: no later, older, foreign or rota event.
    assert [(r["id"], r["action"], r["kind"]) for r in trace["preceding_revisions"]] == [
        (h.second["before"]["policy"], "policy.activate", "policy"),
        (h.second["before"]["flag"], "feature_flag.update", "feature_flag"),
        (h.second["before"]["score"], "score.settings", "score")]
    assert trace["window_hours"] == 24 and trace["revisions_truncated"] is False
    # A job that has not started has neither timing.
    waiting = h.get("operator", f"/api/console/jobs/{h.second['queued']}/trace")["job"]
    assert waiting["queue_delay_ms"] is None and waiting["run_duration_ms"] is None and waiting["release"] == "unknown"
    assert h.client("operator").get(f"/api/console/jobs/{MISSING}/trace").status_code == 404


def test_a_long_run_of_changes_says_it_was_cut(world, monkeypatch):
    monkeypatch.setitem(s.CONSOLE_LIMITS, "trace_revisions", 2)
    trace = world.get("operator", f"/api/console/jobs/{world.first['slow']}/trace")
    assert len(trace["preceding_revisions"]) == 2 and trace["revisions_truncated"] is True


def test_config_revisions_list_only_configuration_changes_in_scope(world):
    h = world
    path = f"/api/console/config-revisions?organisation_id={h.second['organisation_id']}"
    rows = h.get("operator", path)["revisions"]
    assert [row["action"] for row in rows] == ["policy.retire", "policy.activate", "feature_flag.update", "score.settings", "policy.create"]
    assert {row["organisation_id"] for row in rows} == {h.second["organisation_id"]}
    assert h.get("operator", path + "&department_id=" + h.first["department_id"])["revisions"] == []
    paged = h.get("operator", path + "&offset=1&limit=1")
    assert [row["action"] for row in paged["revisions"]] == ["policy.activate"] and paged["has_more"] is True
    both = h.get("operator", "/api/console/config-revisions?limit=100")["revisions"]
    assert {row["organisation_id"] for row in both} == {h.first["organisation_id"], h.second["organisation_id"]}
    assert {row["kind"] for row in both} <= set(s.CONSOLE_REVISION_KINDS)


def test_incidents_and_sign_in_outcomes_are_counts_and_states(world):
    h = world
    page = h.get("operator", f"/api/console/incidents?organisation_id={h.second['organisation_id']}")
    assert [(row["source"], row["state"]) for row in page["incidents"]] == [
        ("synthetic-monitor", "up"), ("synthetic-monitor", "down"), ("synthetic-monitor", "down")]
    assert len(h.get("operator", "/api/console/incidents?state=up")["incidents"]) == 2
    assert h.client("operator").get("/api/console/incidents?state=sideways").status_code == 422
    day, week = page["sign_in_outcomes"]["last_24h"], page["sign_in_outcomes"]["last_7d"]
    assert day["INVALID_LOGIN"] == 1 and week["INVALID_LOGIN"] == 2
    assert "LOGIN_RATE_LIMIT" not in day and week["LOGIN_RATE_LIMIT"] == 1 and "NOT_FOUND" not in week


def test_no_answer_holds_customer_content(world):
    texts = private_texts(world)
    for path, response in every_answer(world).items():
        assert response.status_code == 200, (path, response.text)
        assert response.headers["cache-control"] == "no-store", path
        leaked = sorted(text for text in texts if text in response.text)
        assert not leaked, (path, leaked)
        assert not re.search(r"[^\s\"@]+@[^\s\"@]+\.[a-z]{2,}", response.text), path


def test_private_columns_are_never_selected(world):
    """Redaction by not reading: a later change to the answer cannot leak a column the query never loads."""
    world.client("operator")
    statements = []

    def capture(_conn, _cursor, statement, *_):
        statements.append(statement)
    event.listen(world.app.state.engine, "before_cursor_execute", capture)
    try:
        every_answer(world)
    finally:
        event.remove(world.app.state.engine, "before_cursor_execute", capture)
    console = [text for text in statements if re.search(r"FROM (jobs|audit_events|outbox|monitor_incidents|auth_login_events)\b", text)]
    assert len(console) >= 10
    found = {(column, text[:120]) for text in console for column in PRIVATE_COLUMNS if re.search(re.escape(column) + r"\b", text)}
    assert not found, found
    # The shared private-draft boundary filters by the job's rota; the console itself never reads which rota that is.
    assert not [text[:120] for text in console if "workspace_id" in text.partition("FROM ")[0]]


def test_a_job_on_a_private_draft_stays_with_its_owner(world):
    h = world
    path = "/api/console/jobs?organisation_id=" + h.second["organisation_id"]
    before = h.get("operator", "/api/console/overview")["job_states"]
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, h.second["workspace"])
        access = m.WorkspaceAccessVersion(workspace_id=workspace.id, visibility="private", purpose="sandbox",
                                          actor_id=workspace.created_by, reason=PRIVATE["reason"])
        db.add(access); db.flush()
        workspace.access_version_id = access.id
    assert h.get("operator", path)["jobs"] == []
    assert h.client("operator").get(f"/api/console/jobs/{h.second['slow']}/trace").status_code == 404
    after = h.get("operator", "/api/console/overview")
    assert after["job_states"]["failed"] == before["failed"] - 2
    row = next(row for row in after["organisations"] if row["id"] == h.second["organisation_id"])
    assert (row["active_jobs"], row["failed_jobs_24h"]) == (0, 0)


@pytest.mark.postgres
def test_postgresql_answers_alike_under_the_application_role(runtime, pg):  # noqa: F811
    """JSON reads, grouped CASE counts and prefix filters differ by database, and this role owns no table."""
    h = build_world(runtime, pg.app.state.engine)
    test_no_answer_holds_customer_content(h)
    test_a_slow_job_traces_to_its_release_and_the_configuration_change_before_it(h)
    test_config_revisions_list_only_configuration_changes_in_scope(h)
    test_incidents_and_sign_in_outcomes_are_counts_and_states(h)
    test_jobs_filter_by_organisation_department_status_and_kind_and_page(h)
    test_private_columns_are_never_selected(h)
    test_overview_reports_release_workers_and_each_organisation(h)
    test_a_job_on_a_private_draft_stays_with_its_owner(h)


# The whole allowlist, by hand: a field added to a contract must be reviewed here.
ALLOWED_FIELDS = {
    "ConsoleOverview": "observed_at build environment database_backend operational_faults worker_state workers organisations job_states "
                       "outbox_states incidents_24h",
    "ConsoleBuild": "version commit build_date image_digest release",
    "ConsoleWorker": "worker_id release started_at last_seen_at passes fresh",
    "ConsoleWorkerState": "worker_liveness worker_health worker_health_reason worker_last_seen_age_seconds workers_running",
    "ConsoleSlotLimits": "interactive_limit long_solve_limit cpu_cap",
    "ConsoleOrganisation": "id timezone department_count active_jobs failed_jobs_24h outbox_due outbox_failed worker_slot_limits",
    "ConsoleIncidentCounts": "up down",
    "ConsoleJobAttempt": "attempt worker_id release started_at completed_at status error_code",
    "ConsoleJob": "id organisation_id department_id kind status error_code attempts worker_id release created_at started_at completed_at "
                  "queue_delay_ms run_duration_ms attempt_history",
    "ConsolePage": "offset limit has_more",
    "ConsoleJobPage": "offset limit has_more jobs",
    "ConsoleTraceRevision": "id action kind created_at correlation_id",
    "ConsoleRevision": "id action kind created_at correlation_id organisation_id department_id",
    "ConsoleRevisionPage": "offset limit has_more revisions",
    "ConsoleJobTrace": "job preceding_revisions revisions_truncated window_hours",
    "ConsoleIncident": "id organisation_id department_id source state received_at",
    "ConsoleSignInOutcomes": "last_24h last_7d",
    "ConsoleIncidentPage": "offset limit has_more incidents sign_in_outcomes",
}


def test_console_contracts_hold_exactly_the_reviewed_fields():
    models = {name: value for name, value in vars(s).items() if name.startswith("Console") and isinstance(value, type)}
    assert {name: set(model.model_fields) for name, model in models.items()} == {
        name: set(fields.split()) for name, fields in ALLOWED_FIELDS.items()}
    assert all(model.model_config["extra"] == "forbid" for model in models.values())


def test_revision_families_are_known_audit_families():
    families = {action.partition(".")[0] for action in AUDIT_ACTION_CATALOGUE}
    assert set(get_args(s.ConsoleRevisionKind)) == set(s.CONSOLE_REVISION_KINDS) <= families


def test_reading_the_console_changes_nothing(world):
    def rows():
        with transaction(world.app.state.engine) as db:
            return json.dumps([[str(value) for value in row] for model in (m.Job, m.AuditEvent, m.Outbox, m.MonitorIncident)
                               for row in db.execute(select(model.id, model.revision if hasattr(model, "revision") else model.id)
                                                     .order_by(model.id))])
    world.client("operator")
    before = rows()
    every_answer(world)
    assert rows() == before
