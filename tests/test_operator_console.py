"""The platform operator sees bounded health measures and never customer content."""
from datetime import UTC, date, datetime, timedelta
import json
import re
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, func, select
from sqlalchemy.dialects import postgresql, sqlite

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import CONNECTION_QUARANTINED, bind_organisation, record_fault, transaction
from apps.api.errors import Problem
from apps.api.services import operator_console
from apps.api.services.command_refusals import UNCONFIRMED
from apps.api.services.generation_resume import requeue_conflicted_generation
from apps.api.version import build
from packages.contracts import schemas as s
from packages.domain.worker_contract import JOB_LEASE_SECONDS
from .clock_support import freeze_clock
from .governance_support import identity
from .test_billing_plans import choose, save_plan
from .test_organisation_isolation import second_organisation
from .test_organisation_row_security import SLICE
from .test_postgres_roles import runtime  # noqa: F401 (production-shaped role)

PATH = "/api/console/overview"
PRIVATE = {name: f"PRIVATE-{name}-MARKER" for name in (
    "workspace", "reason", "outbox", "outbox_error", "outbox_key", "snapshot", "result", "progress", "worker", "release")}
KEY = "a1" * 32
OTHER_ROLES = tuple(role for role in s.ROLE_NAMES if role != "operator")


def add_scope(db, department_id, actor_id, now):
    workspace = m.Workspace(department_id=department_id, name=PRIVATE["workspace"], starts_on=date(2026, 10, 4),
                            ends_on=date(2026, 10, 11), created_by=actor_id, last_edited_by=actor_id)
    db.add(workspace)
    db.flush()
    common = {"department_id": department_id, "workspace_id": workspace.id, "requested_by": actor_id,
              "input_fingerprint": "f" * 64, "input_snapshot": {"note": PRIVATE["snapshot"]}}
    old = now - timedelta(days=3)
    db.add_all([
        m.Job(kind="generation", status="queued", created_at=now - timedelta(seconds=30), **common),
        m.Job(kind="feasibility", status="failed", created_at=old, completed_at=now - timedelta(minutes=58),
              result={"note": PRIVATE["result"]}, error_code="Fictional Person", **common),
        m.Job(kind="feasibility", status="failed", created_at=old, completed_at=old, **common),
        m.Job(kind="feasibility", status="running", started_at=old, heartbeat_at=now, attempts=1,
              progress={"note": PRIVATE["progress"]}, **common),
        m.Job(kind="feasibility", status="running", started_at=old, attempts=2,
              heartbeat_at=now - timedelta(seconds=JOB_LEASE_SECONDS + 1),
              read_metadata={"recovery_wait": {"attempt": 2}}, **common),
    ])
    for state, minutes in (("queued", -5), ("failed", -2), ("retry", -7), ("retry", 3)):
        db.add(m.Outbox(department_id=department_id, event_key=f"{PRIVATE['outbox_key']}-{state}-{minutes}-{department_id}",
                        kind="announcement", payload={"note": PRIVATE["outbox"]}, state=state,
                        last_error=PRIVATE["outbox_error"], next_attempt_at=now + timedelta(minutes=minutes)))
    return workspace.id


def build_world(h, owner, monkeypatch):
    now = freeze_clock(monkeypatch)
    with transaction(owner, write=True) as db:
        other = second_organisation(db, db.get(m.Identity, h.seed["identities"]["staff"]).password_hash)
        h.seed["identities"].update(other["identities"])
        add_scope(db, h.seed["department_id"], h.seed["identities"]["coordinator"], now)
        workspace = add_scope(db, other["department_id"], other["identities"]["b_coordinator"], now)
        db.get(m.Person, other["people"][1]).active = False
        db.add_all([
            m.WorkerHeartbeat(worker_id=PRIVATE["worker"], release=PRIVATE["release"], started_at=now - timedelta(days=1),
                              last_seen_at=now, passes=7),
            m.WorkerHeartbeat(worker_id="synthetic-worker-0", release="0.1.1", started_at=now - timedelta(days=9),
                              last_seen_at=now - timedelta(days=2), passes=3),
            m.RateLimit(key_hash=KEY, hits=999, expires_at=now + timedelta(minutes=2)),
            m.RateLimit(key_hash="b2" * 32, hits=5000, expires_at=now)])
    h.second = {**other, "workspace": workspace}
    return h


@pytest.fixture
def world(h, monkeypatch):
    return build_world(h, h.app.state.engine, monkeypatch)


def test_only_the_operator_role_is_admitted(world):
    h = world
    for role in OTHER_ROLES:
        if role not in h.seed["identities"]:
            identity(h, role, [role])
        response = h.client(role).get(PATH)
        assert (response.status_code, response.json()["error"]["code"]) == (403, "FORBIDDEN"), role
    with TestClient(h.app, base_url=h.settings.public_origin) as anonymous:
        assert anonymous.get(PATH).status_code == 401
    assert h.client("operator").get(PATH).status_code == 200


@pytest.mark.parametrize("roles, admitted", [
    (("operator", "staff"), True), (("operator", "admin"), True), (("operator", "auditor"), True),
    (("admin", "auditor"), False), (("admin", "installation_admin"), False), (("auditor", "coordinator", "approver"), False),
    (OTHER_ROLES, False),
])
def test_composite_roles_need_operator_among_them(world, roles, admitted):
    identity(world, "composite", roles)
    assert world.client("composite").get(PATH).status_code == (200 if admitted else 403)


def test_an_expired_or_revoked_operator_grant_is_refused(world):
    ident = identity(world, "former", ["staff"])
    with transaction(world.app.state.engine, write=True) as db:
        scope = {"identity_id": ident, "department_id": world.seed["department_id"], "role": "operator"}
        db.add_all([m.RoleBinding(starts_on=date(2020, 1, 1), ends_on=date(2021, 1, 1), **scope),
                    m.RoleBinding(starts_on=date(2020, 1, 1), revoked=True, **scope)])
    assert world.client("former").get(PATH).status_code == 403


def test_overview_reports_release_workers_and_each_organisation(world):
    h = world
    record_fault(UNCONFIRMED, engine=h.app.state.engine)
    data = h.get("operator", PATH)
    assert data["build"]["version"] == build()["version"]
    assert data["build"]["deployed_release_id"] == build()["deployed_release_id"]
    assert (data["environment"], data["database_backend"]) == ("test", h.app.state.engine.dialect.name)
    assert data["operational_faults"][UNCONFIRMED] == 1
    assert data["worker_state"] == {"worker_liveness": "running", "workers_running": 1, "worker_health": "healthy",
                                    "worker_last_seen_age_seconds": 0, "worker_health_reason": None}
    assert data["rate_limits"]["active_counters"] >= 1 and data["rate_limits"]["peak_hits"] == 999
    rows = {row["id"]: row for row in data["organisations"]}
    assert set(rows) == {h.seed["organisation_id"], h.second["organisation_id"]}
    assert data["next_after_id"] is None
    second = rows[h.second["organisation_id"]]
    assert second["paused"] is False
    assert second["jobs"] == {"queued": 1, "running": 2, "expired_running_job_leases": 1,
                              "jobs_waiting_for_recovery": 1, "running_jobs_without_lease_start": 0,
                              "oldest_queued_job_age_seconds": 30, "failed_jobs_24h": 1}
    assert second["delivery"] == {"due": 2, "retrying": 2, "lag_seconds": 420, "failed_enqueued_24h": 1}
    assert second["plan"] == {"plan_id": None, "status": "none", "usage": {
        "people": {"used": 1, "limit": None}, "departments": {"used": 1, "limit": None}}}
    assert rows[h.seed["organisation_id"]]["jobs"]["failed_jobs_24h"] == 1


@pytest.mark.parametrize("timeout, expiry_age, counted", [
    (180, timedelta(seconds=1), True),
    (180, timedelta(hours=23, minutes=58), True),
    (37, timedelta(days=1, seconds=-1), True),
    (37, timedelta(days=1), True),
    (37, timedelta(days=1, seconds=1), False),
])
def test_unclaimed_validation_expires_on_read_without_changing_its_stored_state(world, timeout, expiry_age, counted):
    h = world
    object.__setattr__(h.settings, "worker_heartbeat_max_age_seconds", timeout)
    with transaction(h.app.state.engine, write=True) as db:
        check = m.Job(department_id=h.second["department_id"], workspace_id=h.second["workspace"],
                      requested_by=h.second["identities"]["b_coordinator"], kind="validation", status="queued",
                      created_at=m.now() - expiry_age - timedelta(seconds=timeout),
                      input_fingerprint="e" * 64, input_snapshot={"validation_request_key": "synthetic"})
        db.add(check)
    rows = h.get("operator", PATH)["organisations"]
    jobs = next(row["jobs"] for row in rows if row["id"] == h.second["organisation_id"])
    # The fixture also has one queued generation and one old job that completed recently.
    assert (jobs["queued"], jobs["failed_jobs_24h"]) == (1, 1 + counted)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Job, check.id).status == "queued"


def test_usage_matches_the_billing_view_without_private_terms(world):
    plan = save_plan(world, name="Synthetic plan name", description="Synthetic private terms")
    choose(world, plan, trial=True)
    billing = world.get("billing", "/api/billing")
    response = world.get("operator", PATH)
    row = next(row for row in response["organisations"] if row["id"] == world.seed["organisation_id"])
    assert row["plan"] == {"plan_id": plan["id"], "status": "trial", "usage": billing["usage"]}
    assert plan["name"] not in str(response) and plan["description"] not in str(response)


def test_no_answer_holds_customer_content(world):
    texts = {*PRIVATE.values(), KEY, "Fictional Person", world.second["workspace"]}
    with transaction(world.app.state.engine) as db:
        for column in (m.Person.display_name, m.Identity.display_name, m.Identity.password_hash, m.Account.username, m.Account.email,
                       m.Organisation.name, m.Department.name, m.Workspace.name, m.Policy.name, m.Service.name, m.Location.name,
                       m.AssignmentType.name, m.PersonContact.value, m.Workspace.id, m.Person.id, m.Identity.id):
            texts.update(value for value in db.scalars(select(column)) if value)
    assert len(texts) > 40
    response = world.client("operator").get(PATH)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert not [text for text in texts if text in response.text]
    assert "@" not in response.text


def test_private_columns_are_never_selected_and_health_is_read_only(world):
    client = world.client("operator")
    statements = []

    def capture(_conn, _cursor, statement, *_):
        statements.append(statement)

    engine = world.app.state.engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert client.get(PATH).status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    reads = [sql for sql in statements if re.search(r"FROM (jobs|outbox|rate_limits|people|organisation_subscriptions)\b", sql)]
    assert len([sql for sql in reads if "FROM jobs" in sql]) == 2
    worker_columns = [sql.partition("FROM ")[0] for sql in statements if "FROM worker_heartbeats" in sql]
    assert worker_columns and all("worker_id" not in columns for columns in worker_columns)
    private = ("outbox.payload", "outbox.last_error", "outbox.event_key", "jobs.input_snapshot", "jobs.result",
               "jobs.progress", "jobs.requested_by", "jobs.resume_state", "jobs.error_code", "rate_limits.key_hash",
               "departments.name", "workspaces.name", "people.display_name")
    assert not [(col, sql[:120]) for sql in reads for col in private if col in sql]
    assert not [sql for sql in reads if "workspace_id" in sql.partition("FROM ")[0]]
    assert not [sql for sql in statements if re.search(
        r"(?:INSERT INTO|UPDATE|DELETE FROM) (?:jobs|outbox|audit_events|people|organisation_subscriptions|worker_heartbeats)\b", sql)]


def test_a_job_on_a_private_draft_stays_with_its_owner(world):
    h = world
    path = jobs_path(h.second)
    before = h.get("operator", path)["jobs"]
    assert before
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, h.second["workspace"])
        access = m.WorkspaceAccessVersion(workspace_id=workspace.id, visibility="private", purpose="sandbox",
                                          actor_id=workspace.created_by, reason=PRIVATE["reason"])
        db.add(access)
        db.flush()
        workspace.access_version_id = access.id
    assert h.get("operator", path) == {"jobs": [], "next_cursor": None}
    assert h.get("operator", f"{path}/{before[0]['id']}", status=404)["error"]["code"] == "NOT_FOUND"
    rows = h.get("operator", PATH)["organisations"]
    row = next(row for row in rows if row["id"] == h.second["organisation_id"])
    assert row["jobs"] == {"queued": 0, "running": 0, "expired_running_job_leases": 0,
                           "jobs_waiting_for_recovery": 0, "running_jobs_without_lease_start": 0,
                           "oldest_queued_job_age_seconds": None, "failed_jobs_24h": 0}


def test_the_page_boundary_is_stable_and_exclusive(world):
    client = world.client("operator")
    first = world.get("operator", PATH + "?limit=1")
    after = first["next_after_id"]
    assert [item["id"] for item in first["organisations"]] == [after]
    assert world.get("operator", PATH + "?limit=1")["organisations"] == first["organisations"]
    last = world.get("operator", f"{PATH}?limit=1&after_id={after}")
    assert last["next_after_id"] is None
    assert [after, last["organisations"][0]["id"]] == sorted([world.seed["organisation_id"], world.second["organisation_id"]])
    for params in ({"limit": 0}, {"limit": s.CONSOLE_LIMITS["organisations"] + 1}, {"after_id": "not-an-id"}):
        assert client.get(PATH, params=params).status_code == 422


CONTEXT = "current_setting('rota.organisation_id', true)"


def enforce(owner, *tables):
    with owner.begin() as db:
        for table in tables:
            if table in ("departments", "people"):
                db.exec_driver_sql(f"CREATE POLICY synthetic_owner ON {table} USING (organisation_id = {CONTEXT})")
            elif table == "audit_events":
                db.exec_driver_sql(f"CREATE POLICY synthetic_owner ON audit_events USING (organisation_id = {CONTEXT})")
            elif table == "jobs":
                db.exec_driver_sql("""CREATE POLICY synthetic_owner ON jobs USING (EXISTS (SELECT 1 FROM departments d
                    WHERE d.id = jobs.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))""")
            elif table == "outbox":
                db.exec_driver_sql("""CREATE POLICY synthetic_owner ON outbox USING (EXISTS (SELECT 1 FROM departments d
                    WHERE d.id = outbox.department_id AND d.organisation_id = current_setting('rota.organisation_id', true)))""")
            db.exec_driver_sql(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            db.exec_driver_sql(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


@pytest.mark.postgres
def test_enforced_row_security_still_shows_the_operator_every_organisation(runtime, pg, monkeypatch):  # noqa: F811
    h = build_world(runtime, pg.app.state.engine, monkeypatch)
    engine, seen = h.app.state.engine, {}
    h.client("operator")
    evidence = slow_run(h, pg.app.state.engine)
    enforce(pg.app.state.engine, *SLICE.TABLES, "jobs", "outbox", "people", "audit_events")
    check_slow_run(h, *evidence)
    for name, context in (("none", None), ("first", h.seed), ("second", h.second)):
        with transaction(engine) as db:
            if context:
                bind_organisation(db, context["organisation_id"])
            seen[name] = set(db.scalars(select(m.Job.department_id).distinct()))
    assert seen == {"none": set(), "first": {h.seed["department_id"]}, "second": {h.second["department_id"]}}
    test_overview_reports_release_workers_and_each_organisation(h)
    # Sign-in itself reads departments before it knows the organisation. Exercise the service with those secured too.
    enforce(pg.app.state.engine, "departments")
    with transaction(engine) as db:
        assert db.scalar(select(func.count()).select_from(m.Department)) == 0
    actor = Actor("operator", h.seed["department_id"], h.seed["organisation_id"], "Fictional",
                  frozenset({"operator"}), None, "session")
    data = operator_console.overview(engine, lambda db: actor, h.settings, after_id=None, limit=2)
    assert {row.id: row.plan.usage.departments.used for row in data.organisations} == {
        h.seed["organisation_id"]: 1, h.second["organisation_id"]: 1}


@pytest.mark.postgres
def test_postgresql_answers_alike_under_the_application_role(runtime, pg, monkeypatch):  # noqa: F811
    h = build_world(runtime, pg.app.state.engine, monkeypatch)
    test_no_answer_holds_customer_content(h)
    test_private_columns_are_never_selected_and_health_is_read_only(h)
    test_overview_reports_release_workers_and_each_organisation(h)
    test_usage_matches_the_billing_view_without_private_terms(h)
    test_a_job_on_a_private_draft_stays_with_its_owner(h)


@pytest.mark.parametrize("roles, grants", [
    (OTHER_ROLES, {}), (("auditor",), {}), (("operator",), {"support_grant_id": "support"}),
    (("operator",), {"agent_grant_id": "agent"}),
])
def test_no_tenant_or_delegated_access_even_with_combined_roles(roles, grants):
    actor = Actor("id", "dept", "org", "Fictional", frozenset(roles), None, "session", **grants)
    with pytest.raises(Problem) as denied:
        operator_console._require_operator(actor)
    assert (denied.value.status, denied.value.code) == (403, "FORBIDDEN")
    operator_console._require_operator(Actor("id", "dept", "org", "Fictional", frozenset({"operator"}), None, "session"))


def test_no_lag_is_distinct_from_due_now_and_clock_skew():
    now = datetime(2026, 2, 1, tzinfo=UTC)
    assert operator_console._age(now, None) is None
    assert operator_console._age(now, now) == 0
    assert operator_console._age(now, now + timedelta(seconds=1)) == 0
    assert operator_console._age(now, now - timedelta(seconds=40)) == 40
    assert operator_console._plan(None, None, "Fictional Person", now) is None


def test_stored_values_outside_the_allowlists_never_reach_the_operator(monkeypatch):
    monkeypatch.setattr(operator_console, "operational_faults", lambda _: {
        UNCONFIRMED: 2, CONNECTION_QUARANTINED: 1, "FICTIONAL_PERSON": 3, "person@example.test": 4})
    assert operator_console._faults(None) == {UNCONFIRMED: 2, CONNECTION_QUARANTINED: 1, "unknown": 7}
    monkeypatch.delenv("SHIFTEZ_RELEASE_COMMIT", raising=False)
    monkeypatch.setenv("ROTA_BUILD_COMMIT", "private")
    monkeypatch.setenv("ROTA_IMAGE_DIGEST", "sha256:private-text")
    assert operator_console._build().commit is None and operator_console._build().image_digest is None
    monkeypatch.setenv("ROTA_BUILD_COMMIT", "abcde12")
    monkeypatch.setenv("ROTA_IMAGE_DIGEST", "sha256:" + "f" * 64)
    assert operator_console._build().commit == "abcde12" and operator_console._build().image_digest == "sha256:" + "f" * 12


def test_console_contracts_hold_exactly_the_reviewed_fields():
    allowed = {
        "ConsoleOverview": "observed_at build environment database_backend operational_faults worker_state rate_limits organisations next_after_id",
        "ConsoleBuild": "version deployed_release_id commit image_digest",
        "ConsoleWorkerState": "worker_liveness worker_health worker_health_reason worker_last_seen_age_seconds workers_running",
        "ConsoleJob": "id kind status created_at attempts elapsed_seconds",
        "ConsoleJobPage": "jobs next_cursor",
        "ConsoleJobTrace": "job queue_delay_seconds request_preparation_seconds preparation_seconds search_seconds "
                           "worker_release window_hours preceding_revisions revisions_truncated",
        "ConsoleRevision": "event_id action department_revision created_at",
        "ConsoleJobs": "queued oldest_queued_job_age_seconds running expired_running_job_leases running_jobs_without_lease_start jobs_waiting_for_recovery failed_jobs_24h",
        "ConsoleDelivery": "due lag_seconds retrying failed_enqueued_24h",
        "ConsoleOrganisation": "id paused jobs delivery plan",
        "ConsolePlan": "plan_id status usage",
        "ConsoleRateLimits": "active_counters peak_hits",
    }
    models = {name: value for name, value in vars(s).items() if name.startswith("Console") and isinstance(value, type)}
    assert {name: set(model.model_fields) for name, model in models.items()} == {
        name: set(fields.split()) for name, fields in allowed.items()}
    assert set(s.CONSOLE_REVISION_ACTIONS) <= s.AUDIT_ACTION_CATALOGUE.keys()
    assert set(s.PlanUsages.model_fields) == {"people", "departments"}
    assert set(s.PlanUsage.model_fields) == {"used", "limit"}
    assert all(model.model_config["extra"] == "forbid" for model in models.values())


def jobs_path(scope):
    return f"/api/console/organisations/{scope['organisation_id']}/jobs"


def slow_run(h, owner):
    # Predate every other event, including setup. The fixture's old failed job took almost three days.
    created = m.now() - timedelta(days=7)
    start, end = created + timedelta(seconds=17.25), created + timedelta(days=4)
    scope = h.second
    with transaction(owner, write=True) as db:
        job = m.Job(id=m.uid(), department_id=scope["department_id"], workspace_id=scope["workspace"],
                    requested_by=scope["identities"]["b_coordinator"], kind="generation", status="succeeded",
                    created_at=created, started_at=start, completed_at=end, attempts=1, worker_id=PRIVATE["worker"],
                    input_fingerprint=KEY, input_snapshot=PRIVATE, read_metadata={
                        "worker_release": "9.8.7+1234567", "attempt_history": [
                            {"attempt": 1, "started_at": start.isoformat(), "completed_at": end.isoformat(),
                             "status": "succeeded", "worker_id": PRIVATE["worker"], "release": "0.1.2+abcdef0",
                             "finished_by_claimant": True,
                             "error_code": PRIVATE["reason"]}]},
                    result={"note": PRIVATE["result"], "phase_timings": {
                        "preparation_seconds": 23.75, "search_seconds": 321.5, "secret": PRIVATE["reason"]}},
                    progress={"note": PRIVATE["progress"], "phase_timings": {
                        "request_preparation_seconds": 4.25, "search_seconds": 0}})
        db.add(job)

        def audit(action, age, *, tenant=scope, outcome="success", private=False):
            detail = {"changes": PRIVATE}
            if action == "planning.settings.rollback":
                # A string containing a serialized reference is still a string on both databases.
                detail["input_changes"] = ["not-json", json.dumps({
                    "kind": "department", "id": scope["department_id"], "revision": 999})]
            if action == "score.settings":
                detail["input_changes"] = [
                    {"kind": "department", "id": h.seed["department_id"], "revision": 911},
                    {"kind": "department", "id": scope["department_id"], "revision": 42}]
            item = m.AuditEvent(id=m.uid(), department_id=tenant["department_id"], organisation_id=tenant["organisation_id"],
                                actor_id=scope["identities"]["b_coordinator"], action=action, outcome=outcome,
                                created_at=created - age, reason=PRIVATE["reason"], correlation_id=PRIVATE["worker"],
                                detail={"private": True} if private else detail)
            db.add(item)
            return item.id

        one = timedelta(seconds=1)
        before = audit("planning.settings.rollback", one)
        boundary = audit("score.settings", timedelta(hours=s.CONSOLE_LIMITS["trace_hours"]))
        audit("score.settings", timedelta(hours=s.CONSOLE_LIMITS["trace_hours"]) + one)
        audit("department.settings", -one)
        audit("department.settings", timedelta(0))
        audit("catalogue.update", one, private=True)
        audit("catalogue.update", one, outcome="denied")
        audit("catalogue.update", one, tenant=h.seed)
        audit("catalogue." + PRIVATE["reason"], one)
        audit("auth.sign_in", one)
        audit("policy.activate", one)  # No department-wide policy as evidence.
        ident = job.id
    return ident, [before, boundary]


def check_slow_run(h, ident, events):
    path = jobs_path(h.second)
    client = h.client("operator")
    slowest = client.get(path, params={"sort": "slowest", "limit": 1})
    assert slowest.status_code == 200 and slowest.headers["cache-control"] == "no-store"
    page = slowest.json()
    assert page["next_cursor"] and len(page["jobs"]) == 1
    job, = page["jobs"]
    assert job["id"] == ident and job["elapsed_seconds"] == 345600
    trace = client.get(f"{path}/{ident}")
    assert trace.status_code == 200 and trace.headers["cache-control"] == "no-store"
    detail = trace.json()
    assert detail["job"] == job
    assert detail["queue_delay_seconds"] == 17.25
    assert detail["request_preparation_seconds"] == 4.25
    assert detail["preparation_seconds"] == 23.75
    assert detail["search_seconds"] == 321.5
    assert detail["worker_release"] == "0.1.2+abcdef0"
    assert detail["window_hours"] == s.CONSOLE_LIMITS["trace_hours"] and not detail["revisions_truncated"]
    assert [(item["event_id"], item["action"], item["department_revision"]) for item in detail["preceding_revisions"]] == [
        (events[0], "planning.settings.rollback", None), (events[1], "score.settings", 42)]
    for text in (*PRIVATE.values(), KEY, h.second["workspace"], h.second["department_id"], h.second["identities"]["b_coordinator"]):
        assert text not in trace.text + slowest.text
    other = jobs_path(h.seed)
    assert ident not in client.get(other).text
    for key in (ident, m.uid()):
        assert h.get("operator", f"{other}/{key}", status=404)["error"]["code"] == "NOT_FOUND"
    for url, sort in ((other, "slowest"), (path, "newest")):
        assert client.get(url, params={"cursor": page["next_cursor"], "sort": sort}).status_code == 422


def test_operator_finds_slow_job_and_traces_only_its_own_evidence(world):
    evidence = slow_run(world, world.app.state.engine)
    check_slow_run(world, *evidence)


def test_job_paging_is_bounded_exclusive_and_stable_across_equal_keys(world):
    h = world
    url = jobs_path(h.second)
    now = m.now()
    with transaction(h.app.state.engine, write=True) as db:
        for duration in (0, 0, 1):
            db.add(m.Job(department_id=h.second["department_id"], workspace_id=h.second["workspace"],
                         requested_by=h.second["identities"]["b_coordinator"], kind="validation", status="succeeded",
                         created_at=now - timedelta(seconds=5), completed_at=now - timedelta(seconds=4, microseconds=-duration),
                         attempts=1, input_fingerprint=KEY, input_snapshot={}))
    client = h.client("operator")
    for sort, order in (("newest", "created_at"), ("slowest", "elapsed_seconds")):
        all_rows = h.get("operator", f"{url}?sort={sort}")["jobs"]
        keys = [(item[order], item["id"]) for item in all_rows]
        assert len(keys) >= 5 and keys == sorted(keys, reverse=True)
        params = {"sort": sort, "limit": 2}
        listed = []
        for _ in range((len(keys) + 1) // 2):
            page = client.get(url, params=params).json()
            listed.extend(page["jobs"])
            if page["next_cursor"] is None:
                break
            params["cursor"] = page["next_cursor"]
        assert listed == all_rows and page["next_cursor"] is None
    for params in ({"sort": "invalid"}, {"cursor": "invalid"}, {"limit": 0}, {"limit": s.CONSOLE_LIMITS["jobs"] + 1}):
        assert client.get(url, params=params).status_code == 422


def test_trace_revisions_are_bounded_with_a_stable_tiebreak(world):
    h = world
    limit = s.CONSOLE_LIMITS["trace_revisions"]
    scope = h.second
    ids = sorted([m.uid() for _ in range(limit + 1)], reverse=True)
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all(m.AuditEvent(id=ident, department_id=scope["department_id"], organisation_id=scope["organisation_id"],
                   actor_id=scope["identities"]["b_coordinator"], action="planning.settings", outcome="success",
                   created_at=m.now() - timedelta(seconds=40), reason=PRIVATE["reason"], correlation_id=m.uid(), detail={})
                   for ident in ids)
    path = jobs_path(scope)
    queued = next(row for row in h.get("operator", path)["jobs"] if row["status"] == "queued")
    data = h.get("operator", f"{path}/{queued['id']}")
    assert data["revisions_truncated"] and [row["event_id"] for row in data["preceding_revisions"]] == ids[:limit]
    assert all(data[key] is None for key in ("queue_delay_seconds", "preparation_seconds", "search_seconds", "worker_release"))


def test_trace_retains_only_recorded_measures_and_the_matching_attempt():
    created = datetime(2026, 10, 4, tzinfo=UTC)
    first, last = created + timedelta(seconds=5), created + timedelta(minutes=30)
    row = SimpleNamespace(status="succeeded", worker_lost=False, attempts=2, created_at=created, started_at=last,
                          first_attempt=1, first_started_at=first.isoformat(), last_attempt=2, last_finished_by_claimant=True,
                          last_started_at=last.isoformat(), last_status="succeeded", last_release="1.0.1+f09cafe",
                          result_request_preparation_seconds=None, result_preparation_seconds=0, result_search_seconds=12.5,
                          progress_request_preparation_seconds=0.25, progress_preparation_seconds=12, progress_search_seconds=2)
    assert operator_console._recorded_release(row) == "1.0.1+f09cafe"
    assert operator_console._recorded_release(SimpleNamespace(**(vars(row) | {"status": "applied"}))) == "1.0.1+f09cafe"
    assert operator_console._timings(row) == {"queue_delay_seconds": 5, "request_preparation_seconds": 0.25,
                                              "preparation_seconds": 0, "search_seconds": 12.5}
    for changes in ({"last_release": "person@example.test"}, {"last_release": "1.0.1+PRIVATE"},
                    {"last_finished_by_claimant": None}, {"last_finished_by_claimant": 1}, {"last_finished_by_claimant": "true"},
                    {"last_attempt": 1}, {"last_started_at": first.isoformat()}, {"last_status": "lease_expired"},
                    {"last_release": None}, {"worker_lost": True}, {"status": "running"}, {"last_started_at": "invalid"}):
        assert operator_console._recorded_release(SimpleNamespace(**(vars(row) | changes))) is None
    row.first_attempt = 2
    row.status = "running"
    assert operator_console._timings(row)["queue_delay_seconds"] is None
    assert operator_console._timings(row)["search_seconds"] == 2
    for invalid in (-1, True, "1", {}, None, float("nan"), float("inf")):
        row.progress_search_seconds = invalid
        assert operator_console._timings(row)["search_seconds"] is None
    assert operator_console._seconds(created, created - timedelta(seconds=1)) is None


def test_requeued_first_attempt_keeps_only_a_valid_initial_queue_delay(monkeypatch):
    created = datetime(2026, 10, 4, tzinfo=UTC)
    freeze_clock(monkeypatch, created + timedelta(minutes=3))
    first = created + timedelta(seconds=5)
    row = SimpleNamespace(attempts=1, revision=1, created_at=created, started_at=first,
                          first_attempt=1, first_started_at=first.isoformat())
    requeue_conflicted_generation(row, {}, {}, prepared=None, checkpoint=None)
    assert row.status == "queued" and row.started_at is None and row.attempts == 1
    assert operator_console._timings(row)["queue_delay_seconds"] == 5
    for changes in ({"first_attempt": True}, {"first_attempt": 2}, {"first_started_at": "invalid"},
                    {"first_started_at": first.replace(tzinfo=None).isoformat()}, {"attempts": 0}):
        assert operator_console._timings(SimpleNamespace(**(vars(row) | changes)))["queue_delay_seconds"] is None


@pytest.mark.parametrize("dialect", [sqlite.dialect(), postgresql.dialect()])
def test_trace_queries_project_only_scalars_and_keep_payloads_off_the_list(dialect):
    bind = SimpleNamespace(dialect=dialect, get_execution_options=lambda: {})
    db = SimpleNamespace(get_bind=lambda: bind, bind=bind)
    query = operator_console._job_query(db, m.uid())
    listing = str(query.add_columns(operator_console._elapsed_us(db)).compile(dialect=dialect))
    assert "departments.organisation_id =" in listing and "workspaces.department_id = jobs.department_id" in listing
    assert not any(key in listing for key in ("jobs.result", "jobs.progress", "jobs.read_metadata", "jobs.input_snapshot"))
    detail = operator_console._evidence(db, query.where(m.Job.id == m.uid()))
    sql = str(detail.compile(dialect=dialect))
    assert "job_feasibility_results.attempt = jobs.attempts" in sql
    assert not any(key in sql for key in ("jobs.input_snapshot", "jobs.requested_by", "jobs.resume_state", "worker_heartbeats"))
    assert set(detail.selected_columns.keys()) == {
        "id", "department_id", "kind", "status", "created_at", "started_at", "completed_at", "attempts",
        "first_attempt", "first_started_at", "last_attempt", "last_started_at", "last_status", "last_release",
        "last_finished_by_claimant", "worker_lost",
        "result_request_preparation_seconds", "result_preparation_seconds", "result_search_seconds",
        "progress_request_preparation_seconds", "progress_preparation_seconds", "progress_search_seconds"}
    revision = select(m.AuditEvent.id, operator_console._department_revision(db))
    query = str(revision.compile(dialect=dialect))
    assert "audit_events.department_id" in query and "audit_events.reason" not in query
