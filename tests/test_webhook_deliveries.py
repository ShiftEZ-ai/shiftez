"""Safe, scoped delivery history and replay from a listed revision."""
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

from fastapi import FastAPI
import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import organisation_engine, transaction
from apps.api.errors import Problem
from apps.api.services import webhook_deliveries as history, webhook_management as management, webhooks
from packages.contracts import schemas as s
from .webhook_support import STAMP, dead_letters

PATH = "/api/webhooks/deliveries"
ACTOR = Actor("id", "dept", "org", "Synthetic", frozenset({"admin"}), None, "session")
SETTINGS = SimpleNamespace(environment="test", fmuc_data_key=None)


def _row():
    return SimpleNamespace(id=m.uid(), endpoint_id=m.uid(), revision=2, state="dlq", attempts=1,
                           last_status=400, created_at=STAMP, delivered_at=None, next_attempt_at=STAMP)


def test_replay_limits_first_and_rechecks_current_manage_authority_inside_writer(monkeypatch):
    app = FastAPI()
    app.state.engine, app.state.settings = object(), SETTINGS
    request = SimpleNamespace(cookies={"session": "cookie"},
                              state=SimpleNamespace(database=SimpleNamespace(), correlation_id="correlation"))
    events = []

    def authorise(req, db, *, write):
        assert req is request and write
        events.append(db)
        return ACTOR if db == "admit" else replace(ACTOR, roles=frozenset({"auditor"}))

    monkeypatch.setattr(management, "transaction", lambda _: nullcontext("admit"))
    monkeypatch.setattr(management, "retry_write", lambda _, save: save("writer"))
    management.register(app, authorise, events.append, "session")
    replay = next(route.endpoint for route in app.routes if route.path == PATH + "/{delivery_id}/replay")
    with pytest.raises(Problem) as refused:
        replay(request, m.uid(), s.WebhookRevision(expected_revision=1))
    assert refused.value.status == 403
    assert events == ["cookie", "admit", "writer"] and request.state.database.write_intent


def test_bounded_projection_and_signed_scope_before_any_read():
    queries, rows = [], [_row() for _ in range(4)]
    endpoint = rows[0].endpoint_id
    for row in rows:
        row.endpoint_id = endpoint

    def execute(query):
        queries.append(query)
        return SimpleNamespace(all=lambda: rows)

    def scalars(query):
        queries.append(query)
        return [rows[0].id]

    db = SimpleNamespace(execute=execute, scalars=scalars, info={"rota_organisation_id": ACTOR.organisation_id})
    page = history.list_deliveries(db, ACTOR, SETTINGS, endpoint, 3, None)
    result = s.WebhookDeliveryList.model_validate(page)
    assert [item.can_replay for item in result.deliveries] == [True, False, False]
    assert len(queries) == 2
    statement = str(queries[0].compile(compile_kwargs={"literal_binds": True}))
    assert "ORDER BY webhook_deliveries.created_at DESC, webhook_deliveries.id DESC" in statement
    assert "LIMIT 4" in statement and endpoint in statement
    for query in queries:
        assert {"org", "dept"} <= {v for v in query.compile().params.values() if isinstance(v, str)}
        assert not {"payload", "delivery_key", "event_id", "last_error", "url"} & set(query.selected_columns.keys())
    assert list(queries[1].selected_columns.keys()) == ["id"]
    cursor = result.next_cursor
    for actor, target, token in (
        (replace(ACTOR, organisation_id="other"), endpoint, cursor),
        (replace(ACTOR, department_id="sibling"), endpoint, cursor),
        (ACTOR, None, cursor), (ACTOR, m.uid(), cursor), (ACTOR, endpoint, cursor + "a"),
    ):
        with pytest.raises(Problem) as rejected:
            history.list_deliveries(db, actor, SETTINGS, target, 3, token)
        assert (rejected.value.status, rejected.value.code) == (422, "INVALID_CURSOR")
    assert len(queries) == 2
    for actor in (replace(ACTOR, roles=frozenset({"auditor"})), replace(ACTOR, support_grant_id="support"),
                  replace(ACTOR, agent_grant_id="agent")):
        page = history.list_deliveries(db, actor, SETTINGS, endpoint, 3, cursor)
        assert not any(item["can_replay"] for item in page["deliveries"])
        assert rows[2].id in queries[-1].compile().params.values()
    assert len(queries) == 5


def test_replay_locks_scoped_delivery_then_active_sources_and_audits_only_safe_fields(monkeypatch):
    row = _row()
    statements, added = [], []

    def scalar(query):
        statements.append(str(query.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})))
        return row if len(statements) == 1 else row.id

    db = SimpleNamespace(scalar=scalar, info={"rota_organisation_id": ACTOR.organisation_id}, add=added.append)
    monkeypatch.setattr(m, "now", lambda: STAMP)
    result = history.replay(db, ACTOR, row.id, "request", expected_revision=2)
    assert s.WebhookDeliveryView.model_validate(result).state == "queued"
    assert row.last_error is None and result["revision"] == 3 and not result["can_replay"]
    locked, active = statements
    assert "FOR UPDATE OF webhook_deliveries" in locked and "FOR SHARE OF" in active
    assert "webhook_deliveries.state = 'dlq'" in active
    for sql in statements:
        assert all(value in sql for value in ("'dept'", "'org'", row.id))
        projection = sql.split("FROM", 1)[0]
        assert all(field not in projection for field in ("payload", "url", "last_error", "event_id", "delivery_key"))
    audit, = added
    assert (audit.actor_id, audit.department_id, audit.correlation_id) == ("id", "dept", "request")
    assert (audit.action, audit.target_id) == ("webhook.delivery.replay", row.id)
    assert audit.detail == {"endpoint_id": row.endpoint_id, "attempts": 1, "revision": 3}


@pytest.fixture
def backlog(h):
    scope = {key: h.seed[key] for key in ("department_id", "organisation_id")}
    bound = organisation_engine(h.app.state.engine, scope["organisation_id"])
    with transaction(bound, write=True) as db:
        rows = dead_letters(db, scope, "sample", 4)
        rows[0].created_at = STAMP - timedelta(seconds=1)
    return bound, scope, rows


def test_keyset_ties_endpoint_filter_and_neighbours(h, backlog):
    bound, scope, rows = backlog
    with transaction(bound, write=True) as db:
        extra, = dead_letters(db, scope, "extra")
        sibling = m.Department(organisation_id=scope["organisation_id"], name="Sibling")
        db.add(sibling)
        db.flush()
        neighbour, = dead_letters(db, {**scope, "department_id": sibling.id}, "sibling")
    with transaction(h.app.state.engine, write=True) as db:
        org = m.Organisation(name="Synthetic neighbour")
        db.add(org)
        db.flush()
        department = m.Department(organisation_id=org.id, name="Other")
        db.add(department)
    with transaction(organisation_engine(h.app.state.engine, org.id), write=True) as db:
        foreign, = dead_letters(db, {"organisation_id": org.id, "department_id": department.id}, "foreign")
    client = h.client("admin")
    assert {item["id"] for item in h.get("admin", PATH)["deliveries"]} == {r.id for r in [*rows, extra]}
    for denied in (foreign, neighbour):
        assert h.get("admin", f"{PATH}?endpoint_id={denied.endpoint_id}") == {"deliveries": [], "next_cursor": None}
        assert client.post(f"{PATH}/{denied.id}/replay", json={"expected_revision": 1}).status_code == 404
    path = f"{PATH}?endpoint_id={rows[0].endpoint_id}&limit=2"
    first = h.get("admin", path)
    cursor = first["next_cursor"]
    second = h.get("admin", f"{path}&cursor={cursor}")
    assert [r["id"] for r in first["deliveries"] + second["deliveries"]] == [
        *sorted((row.id for row in rows[1:]), reverse=True), rows[0].id]
    assert second["next_cursor"] is None
    for url in (f"{path}&cursor={cursor}x", f"{PATH}?cursor={cursor}", f"{PATH}?endpoint_id={extra.endpoint_id}&cursor={cursor}"):
        assert h.get("admin", url, status=422)["error"]["code"] == "INVALID_CURSOR"
    for query in ("limit=0", "limit=101", "endpoint_id=bad", "cursor=" + "a" * 257):
        h.get("admin", f"{PATH}?{query}", status=422)


@pytest.mark.parametrize("h", ["sqlite", "postgresql"], indirect=True)
def test_replay_listed_id_once_without_dispatch_or_private_data(h, backlog, monkeypatch):
    bound, scope, rows = backlog
    monkeypatch.setattr(webhooks, "send", lambda *_: pytest.fail("Replay must not send HTTP"))
    h.get("staff", PATH, status=403)
    listed = h.get("admin", PATH)
    item = listed["deliveries"][0]
    row = next(r for r in rows if r.id == item["id"])
    assert item == {"id": row.id, "endpoint_id": row.endpoint_id, "state": "dlq", "revision": 1,
                    "attempts": 1, "last_status": 400, "created_at": "2026-10-04T12:30:00Z",
                    "delivered_at": None, "next_attempt_at": None, "can_replay": True}
    assert h.get("auditor", PATH)["deliveries"][0] == {**item, "can_replay": False}
    url = f"{PATH}/{item['id']}/replay"
    body = {"expected_revision": item["revision"]}
    assert h.client("auditor").post(url, json=body).status_code == 403
    client = h.client("admin")
    assert client.post(url, json=body, headers={"x-csrf-token": ""}).status_code == 403
    assert client.post(url, json={"expected_revision": 2}).status_code == 409
    response = client.post(url, json=body)
    assert response.status_code == 200
    queued = response.json()
    assert queued["next_attempt_at"]
    assert queued == {**item, "state": "queued", "revision": 2, "can_replay": False,
                      "next_attempt_at": queued["next_attempt_at"]}
    assert client.post(url, json=body).status_code == 409
    assert client.post(url, json={"expected_revision": 2}).status_code == 409
    assert h.get("admin", PATH)["deliveries"][0] == queued
    with transaction(bound) as db:
        saved = db.get(m.WebhookDelivery, row.id)
        assert (saved.delivery_key, saved.attempts, saved.last_error) == (row.delivery_key, 1, None)
        assert db.execute(select(m.WebhookAttempt.attempt, m.WebhookAttempt.status).where(
            m.WebhookAttempt.delivery_id == row.id)).all() == [(1, 400)]
        audit = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "webhook.delivery.replay")).one()
        assert (audit.actor_id, audit.department_id, audit.target_id, audit.correlation_id) == (
            h.seed["identities"]["admin"], scope["department_id"], row.id, response.headers["x-correlation-id"])
        assert audit.detail == {"endpoint_id": row.endpoint_id, "attempts": 1, "revision": 2}
        assert all(value not in str((listed, queued, audit.detail, audit.reason)) for value in
                   ("private-", "sink.example.test", row.event_id, row.delivery_key, row.subscription_id))


@pytest.mark.parametrize("changed", ["endpoint", "subscription", "reactivated", "catalog", "version", "event", "delivered"])
def test_replay_rechecks_eligibility_after_listing(h, backlog, changed):
    bound, _, rows = backlog
    row = rows[0]
    assert all(item["can_replay"] for item in h.get("admin", PATH)["deliveries"])
    with transaction(bound, write=True) as db:
        if changed == "endpoint":
            db.get(m.WebhookEndpoint, row.endpoint_id).state = "disabled"
        elif changed == "subscription":
            db.get(m.WebhookSubscription, row.subscription_id).state = "disabled"
        elif changed == "reactivated":
            db.get(m.WebhookSubscription, row.subscription_id).created_at = STAMP + timedelta(seconds=1)
        elif changed == "catalog":
            db.scalar(select(m.PublicEventCatalog).where(m.PublicEventCatalog.event_type == "sample")).status = "retired"
        elif changed == "version":
            db.get(m.WebhookDelivery, row.id).payload = {"version": 2}
        elif changed == "event":
            db.get(m.Outbox, row.event_id).state = "queued"
        else:
            db.get(m.WebhookDelivery, row.id).state = "delivered"
    item = next(r for r in h.get("admin", PATH)["deliveries"] if r["id"] == row.id)
    assert not item["can_replay"]
    response = h.client("admin").post(f"{PATH}/{row.id}/replay", json={"expected_revision": row.revision})
    assert response.status_code == 409 and response.json()["error"]["code"] == "WEBHOOK_NOT_REPLAYABLE"
    with transaction(bound) as db:
        assert db.get(m.WebhookDelivery, row.id).state == item["state"]
        assert not db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == "webhook.delivery.replay"))
