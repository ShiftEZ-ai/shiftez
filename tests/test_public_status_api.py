"""The status page sees a fixed vocabulary even if signed in or the database is unavailable."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from apps.api import agent_transport, main, models as m
from apps.api.auth import Actor
from apps.api.db import DatabaseReadTimeout, transaction
from apps.api.errors import Problem
from apps.api.services import public_status
from packages.contracts import schemas as s

STATUS = "/api/status"
NOTICES = STATUS + "/notices"
INTAKE = STATUS + "/intake"
NOTICE = {"kind": "incident", "component": "api", "state": "investigating", "starts_at": "2020-01-01T01:00:00+01:00"}
REPORT = {"kind": "incident", "area": "sign_in", "symptom": "slow"}
PRIVATE = "Synthetic Person, tenant.example.invalid, Bearer SyntheticSecret"
DATABASES = ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)]


def test_public_client_exports_match_status_contracts():
    from scripts.generate_contracts import render

    source, schemas = render()
    for model in (s.PublicStatus, s.PublicStatusComponent, s.PublicStatusNotice,
                  s.StatusIntakeCreate, s.StatusIntakeCreated, s.StatusIntakeEntry, s.StatusIntakeList,
                  s.StatusNoticeCreate, s.StatusNoticeUpdate, s.StatusNoticeEntry, s.StatusNoticeList):
        assert f"export type {model.__name__} = " in source
        assert schemas[model.__name__] == model.model_json_schema()


@pytest.mark.parametrize("field,instant", [
    ("starts_at", "0001-01-01T00:00:00+01:00"), ("ends_at", "9999-12-31T23:59:59-01:00"),
])
def test_notice_rejects_out_of_range_utc_instants(field, instant):
    with pytest.raises(ValidationError, match="representable in UTC"):
        s.StatusNoticeCreate.model_validate({**NOTICE, field: instant})


def test_notice_is_private_by_default_and_uses_utc():
    draft = s.StatusNoticeCreate.model_validate(NOTICE)
    assert draft.approved is False
    assert draft.model_dump(mode="json")["starts_at"] == "2020-01-01T00:00:00Z"
    with pytest.raises(ValidationError):
        s.StatusNoticeCreate(**NOTICE, approved=1)


def test_intake_accepts_only_structured_fields():
    assert s.StatusIntakeCreate.model_validate(REPORT).model_dump() == REPORT
    for field in (*REPORT, "message", "organisation_id", "contact"):
        with pytest.raises(ValidationError):
            s.StatusIntakeCreate.model_validate({**REPORT, field: PRIVATE})


@pytest.mark.parametrize("roles,grant", [
    (frozenset(s.ROLE_NAMES) - {"operator"}, {}),
    (frozenset({"operator"}), {"agent_grant_id": "synthetic-agent"}),
    (frozenset({"operator"}), {"support_grant_id": "synthetic-support"}),
])
def test_private_status_access_denied_before_data_access(roles, grant):
    actor = Actor("identity", "department", "organisation", "Synthetic", roles, None, "session", **grant)
    notice = s.StatusNoticeCreate.model_validate(NOTICE)
    update = s.StatusNoticeUpdate(**NOTICE, expected_revision=1, approved=True)
    for operation, args in (
        (public_status.list_intakes, (1, 0)), (public_status.list_notices, (1, 0)),
        (public_status.save_notice, (notice, "create")), (public_status.save_notice, (update, "edit", "notice")),
    ):
        with pytest.raises(Problem) as refused:
            operation(None, actor, *args)
        assert (refused.value.status, refused.value.code) == (403, "FORBIDDEN")


@pytest.fixture
def anonymous(h):
    return TestClient(h.app, base_url=h.settings.public_origin, headers={"origin": h.settings.public_origin})


def test_component_health_never_includes_heartbeat_or_tenant_details(h, anonymous):
    now = m.now()
    assert anonymous.get(STATUS).json()["status"] == "unknown"
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.WorkerHeartbeat(worker_id=PRIVATE, started_at=now, last_seen_at=now, release=h.seed["organisation_id"]))
    response = anonymous.get(STATUS)
    assert response.status_code == 200
    body = response.json()
    assert body == {"status": "operational", "observed_at": body["observed_at"], "notices": [],
                    "components": [{"name": key, "status": "operational"} for key in ("api", "database", "worker")]}
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.WorkerHeartbeat, PRIVATE).last_seen_at = now - timedelta(days=2)
    assert anonymous.get(STATUS).json()["status"] == "outage"


@pytest.mark.parametrize("h", DATABASES, indirect=True)
@pytest.mark.parametrize("crowding", ["scheduled", "resolved"])
def test_live_notices_survive_the_public_limit_with_healthy_components(h, anonymous, crowding):
    now = m.now()
    start = now - timedelta(days=2)
    incident = {"kind": "incident", "component": "api", "state": "investigating", "starts_at": start}
    maintenance = {"kind": "maintenance", "component": "worker", "state": "in_progress",
                   "starts_at": start + timedelta(hours=1)}
    scheduled = crowding == "scheduled"
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.WorkerHeartbeat(worker_id=PRIVATE, started_at=now, last_seen_at=now, release=h.seed["organisation_id"]))
        db.add_all([m.StatusNotice(**incident, approved=True), m.StatusNotice(**maintenance, approved=True),
                    m.StatusNotice(**incident, approved=False), m.StatusNotice(**maintenance, approved=True, ends_at=now)])
        for minutes in range(1, 51):
            db.add(m.StatusNotice(kind="maintenance" if scheduled else "incident", state=crowding,
                                  starts_at=now + timedelta(minutes=minutes if scheduled else -minutes),
                                  component="database", approved=True))

    response = anonymous.get(STATUS)
    assert response.status_code == 200 and PRIVATE not in response.text
    status = s.PublicStatus.model_validate(response.json())
    assert status.status == "operational" and all(item.status == "operational" for item in status.components)
    assert status.notices[:2] == [s.PublicStatusNotice(**maintenance), s.PublicStatusNotice(**incident)]
    assert [notice.state for notice in status.notices[2:]] == [crowding] * 48


@pytest.mark.parametrize("error", [OperationalError(None, None, Exception(PRIVATE)), DatabaseReadTimeout()])
def test_database_failure_returns_only_component_states(anonymous, monkeypatch, error):
    def fail(*args):
        raise error

    monkeypatch.setattr(main, "transaction", fail)
    result = anonymous.get(STATUS)
    assert result.status_code == 200
    assert result.json() == {"status": "outage", "observed_at": result.json()["observed_at"], "notices": [],
                             "components": [{"name": "api", "status": "operational"},
                                            {"name": "database", "status": "outage"},
                                            {"name": "worker", "status": "unknown"}]}


@pytest.mark.parametrize("h", DATABASES, indirect=True)
def test_structured_reports_are_private_and_rate_limited(h, anonymous):
    object.__setattr__(h.settings, "public_status_intake_per_hour", 2)
    reports = [REPORT, {"kind": "support", "area": "calendar", "symptom": "help"}]
    for report in reports:
        reply = anonymous.post(INTAKE, json=report)
        assert reply.status_code == 201 and set(reply.json()) == {"id", "received_at"}
    refused = anonymous.post(INTAKE, json=REPORT)
    assert refused.status_code == 429 and int(refused.headers["retry-after"]) > 0
    assert anonymous.get(INTAKE).status_code == 401
    assert anonymous.get(STATUS).json()["notices"] == []
    operator = h.client("operator")
    rows = operator.get(INTAKE).json()["intakes"]
    assert len(rows) == 2
    assert {tuple(row[key] for key in REPORT) for row in rows} == {tuple(item.values()) for item in reports}
    assert operator.get(INTAKE, params={"limit": 1, "offset": 1}).json()["intakes"] == rows[1:]


def test_untrusted_text_rejected_before_storage_audit_and_logs(h, anonymous, caplog):
    operator = h.client("operator")
    with transaction(h.app.state.engine) as db:
        count = db.scalar(select(func.count()).select_from(m.AuditEvent))
    for client, url, fields, keys in (
        (anonymous, INTAKE, REPORT, ["message", "kind", "area", "symptom", PRIVATE]),
        (operator, NOTICES, NOTICE, ["title", "summary", "component", "state", "starts_at", "approved", PRIVATE]),
    ):
        for key in keys:
            response = client.post(url, json={**fields, key: PRIVATE})
            assert response.status_code == 422 and "SyntheticSecret" not in response.text
    assert "SyntheticSecret" not in caplog.text
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.StatusIntake)) is None
        assert db.scalar(select(m.StatusNotice)) is None
        assert db.scalar(select(func.count()).select_from(m.AuditEvent)) == count


@pytest.mark.parametrize("h", DATABASES, indirect=True)
def test_approval_window_and_revocation(h, anonymous):
    operator = h.client("operator")
    for bad in ({"kind": "maintenance"}, {"approved": "yes"}, {"ends_at": NOTICE["starts_at"]}):
        assert operator.post(NOTICES, json={**NOTICE, **bad}).status_code == 422
    for extra in ({"starts_at": "2099-01-01T00:00:00Z"}, {"ends_at": "2020-01-02T00:00:00Z"}):
        assert operator.post(NOTICES, json={**NOTICE, "approved": True, **extra}).status_code == 201
    draft = operator.post(NOTICES, json=NOTICE).json()
    assert draft["revision"] == 1 and draft["approved"] is False
    assert anonymous.get(STATUS).json()["notices"] == []
    path = f"{NOTICES}/{draft['id']}"
    approved = operator.put(path, json={**NOTICE, "approved": True, "expected_revision": 1})
    assert approved.status_code == 200 and approved.json()["revision"] == 2
    assert anonymous.get(STATUS).json()["notices"] == [{**NOTICE, "starts_at": "2020-01-01T00:00:00Z", "ends_at": None}]
    assert operator.put(path, json={**NOTICE, "expected_revision": 2}).status_code == 200
    assert anonymous.get(STATUS).json()["notices"] == []
    scheduled = {"kind": "maintenance", "state": "scheduled", "starts_at": "2099-01-01T00:00:00Z", "component": "worker"}
    assert operator.post(NOTICES, json={**scheduled, "approved": True}).status_code == 201
    assert anonymous.get(STATUS).json()["notices"] == [{**scheduled, "ends_at": None}]
    assert len(operator.get(NOTICES).json()["notices"]) == 4


@pytest.mark.parametrize("h", DATABASES, indirect=True)
def test_concurrent_approval_records_one_change(h):
    operator = h.client("operator")
    row = operator.post(NOTICES, json=NOTICE).json()
    barrier = Barrier(2)

    def approve():
        barrier.wait(timeout=5)
        return operator.put(f"{NOTICES}/{row['id']}", json={**NOTICE, "expected_revision": 1, "approved": True})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result() for future in [pool.submit(approve) for _ in range(2)]]
    assert sorted(reply.status_code for reply in results) == [200, 409]
    assert next(reply for reply in results if reply.status_code == 409).json()["error"]["code"] == "STALE_REVISION"
    with transaction(h.app.state.engine) as db:
        events = db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id == row["id"])).all()
        assert sorted(event.action for event in events) == ["status_notice.create", "status_notice.update"]
        update = next(event for event in events if event.action.endswith(".update"))
        assert update.actor_id == h.seed["identities"]["operator"]
        assert update.detail["changes"] == [{"field": "approved", "before": False, "after": True}]


def test_agent_grant_cannot_manage_notices_or_read_reports(h, anonymous, monkeypatch):
    agent = Actor(h.seed["identities"]["operator"], h.seed["department_id"], h.seed["organisation_id"],
                  "Synthetic", frozenset({"operator"}), None, "", agent_grant_id=m.uid())
    monkeypatch.setattr(agent_transport, "read_actor", lambda request, write: agent)
    assert anonymous.get(NOTICES).status_code == anonymous.get(INTAKE).status_code == 403
    assert anonymous.post(NOTICES, json=NOTICE).status_code == 403
