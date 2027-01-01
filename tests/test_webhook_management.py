"""Webhook management safeguards, using synthetic destinations and keys only."""
from contextlib import contextmanager
from datetime import UTC, datetime
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.data_crypto import decrypt_secret
from apps.api.db import organisation_engine, transaction
from apps.api.errors import Problem
from apps.api.services import audit_log, webhook_management as management, webhooks
from packages.contracts import schemas as s

ENDPOINTS = "/api/webhooks/endpoints"
DESTINATION = "https://sink.example.test/private-path?token=synthetic"
ACTOR = Actor("admin", "dept", "org", "Synthetic", frozenset({"admin"}), None, "session")


@pytest.fixture
def audit_actors(monkeypatch):
    actors = []
    record = audit_log.record_event

    def capture(db, actor, *args, **kwargs):
        actors.append(actor)
        return record(db, actor, *args, **kwargs)

    monkeypatch.setattr(audit_log, "record_event", capture)
    return actors


@pytest.mark.parametrize("outcome", ["delivered", "rejected", "exception"])
def test_ping_only_retries_the_receipt(monkeypatch, outcome, audit_actors):
    endpoint = SimpleNamespace(id="endpoint", revision=2, state="active", url=DESTINATION)
    settings = SimpleNamespace(rate_webhook_ping_per_minute=3)
    events, committed = [], []
    instant = datetime(2026, 12, 1, tzinfo=UTC)

    @contextmanager
    def read(engine):
        events.append("read")
        yield SimpleNamespace(scalar=lambda query: endpoint)
        events.append("closed")

    def retry(bound, save):
        assert bound == "org"
        for pending in ([], committed):
            events.append("record")
            result = save(SimpleNamespace(execute=lambda statement: None, add=pending.append, info={}))
        return result

    def send(row, versions, config, key, payload):
        events.append("send")
        assert row is endpoint and versions == ("version",) and config is settings
        assert key == f"ping:endpoint:{payload['id']}"
        assert payload == {"id": payload["id"], "type": "webhook.test", "version": 1,
                           "occurred_at": instant.isoformat(), "data": {"test": True}}
        if outcome == "exception":
            raise RuntimeError(DESTINATION)
        return (204 if outcome == "delivered" else 400), outcome, 1

    monkeypatch.setattr(m, "now", lambda: instant)
    monkeypatch.setattr(management, "transaction", read)
    monkeypatch.setattr(management, "organisation_engine", lambda engine, org: org)
    monkeypatch.setattr(management, "enforce", lambda *_: events.append("limited"))
    monkeypatch.setattr(management, "retry_write", retry)
    monkeypatch.setattr(webhooks, "active_versions", lambda *_: {endpoint.id: ("version",)})
    monkeypatch.setattr(webhooks, "send", send)
    value = s.WebhookRevision(expected_revision=2)
    result = management.ping(object(), lambda _: ACTOR, endpoint.id, value, settings, "correlation")
    assert events == ["read", "closed", "limited", "read", "closed", "send", "record", "record"]
    assert result == {"status": "delivered" if outcome == "delivered" else "failed",
                      "http_status": {"delivered": 204, "rejected": 400, "exception": None}[outcome]}
    assert audit_actors == [ACTOR, ACTOR]
    receipt, = committed
    assert (receipt.action, receipt.target_id) == ("webhook.endpoint.ping", endpoint.id)
    assert (receipt.actor_id, receipt.department_id, receipt.correlation_id) == ("admin", "dept", "correlation")
    assert receipt.detail == {"revision": 2, **result}
    assert receipt.reason == "Tested webhook endpoint"
    monkeypatch.setattr(management, "enforce", lambda *_: setattr(endpoint, "state", "disabled"))
    with pytest.raises(Problem, match="disabled"):
        management.ping(object(), lambda _: ACTOR, endpoint.id, value, settings, "correlation")
    assert events.count("send") == 1


def test_subscription_audit_retains_actor_and_safe_revision_details(audit_actors):
    endpoint = SimpleNamespace(id="endpoint", state="active", url=DESTINATION)
    sub = SimpleNamespace(id="sub", endpoint_id=endpoint.id, event_type="sample", catalog_version=1,
                          state="active", revision=2)
    reads = iter([endpoint, object(), sub])
    committed = []
    db = SimpleNamespace(scalar=lambda _: next(reads), flush=lambda: None, add=committed.append,
                         info={"correlation_id": "transaction"})
    value = s.WebhookSubscriptionInput(event_type=sub.event_type, catalog_version=1, expected_revision=2)
    webhooks.subscribe(db, ACTOR, endpoint.id, value, "request", expected_revision=value.expected_revision)
    assert audit_actors == [ACTOR]
    receipt, = committed
    assert (receipt.action, receipt.target_id) == ("webhook.subscription.save", sub.id)
    assert (receipt.actor_id, receipt.department_id, receipt.correlation_id) == ("admin", "dept", "request")
    assert receipt.detail == {"endpoint_id": endpoint.id, "catalog_version": 1, "revision": 3}
    assert receipt.reason == "Webhook subscription changed"


def test_webhook_endpoint_client_lengths_match_input_schema():
    fields = s.WebhookEndpointInput.model_json_schema()["properties"]
    lengths = {name: {"min": fields[name]["minLength"], "max": fields[name]["maxLength"]}
               for name in ("name", "url")}
    source = Path("apps/web/src/generated.ts").read_text(encoding="utf-8")
    assert f"export const WEBHOOK_ENDPOINT_FIELDS = {json.dumps(lengths)} as const;" in source


def test_authorise_before_dns_and_recheck_at_every_write_attempt(monkeypatch):
    app = FastAPI()
    app.state.engine, app.state.settings = object(), object()
    events = []
    request = SimpleNamespace(cookies={"session": "cookie"},
                              state=SimpleNamespace(database=SimpleNamespace(), correlation_id="correlation"))

    def authorise(req, db, *, write):
        assert req is request and write is True
        events.append(db)
        return actor

    @contextmanager
    def read(_engine):
        yield "auth"
        events.append("closed")

    def retry(_engine, save):
        save("rolled back")
        return save("committed")

    actor = Actor("operator", "dept", "org", "Operator", frozenset({"operator"}), None, "session")
    monkeypatch.setattr(management, "transaction", read)
    monkeypatch.setattr(management, "retry_write", retry)
    monkeypatch.setattr(management, "create_endpoint", lambda db, *_: db)
    monkeypatch.setattr(webhooks, "validate_url", lambda url: events.append("dns"))
    management.register(app, authorise, events.append, "session")
    create = next(route.endpoint for route in app.routes if route.path == ENDPOINTS and "POST" in route.methods)
    value = s.WebhookEndpointInput(name="Test", url=DESTINATION)
    with pytest.raises(Problem) as denied:
        create(request, value)
    assert denied.value.status == 403 and events == ["cookie", "auth"]
    events.clear()
    actor = ACTOR
    assert create(request, value) == "committed"
    assert events == ["cookie", "auth", "closed", "dns", "rolled back", "committed"]


def test_listing_batches_subscriptions_and_never_reads_a_destination():
    queries = []
    rows = [SimpleNamespace(id=m.uid(), revision=1, name=label, state="active", last_ping_at=None,
                            last_ping_ok=None) for label in ("A", "B", "C")]
    sub = dict(endpoint_id=rows[1].id, id=m.uid(), revision=1, event_type="sample", catalog_version=2, state="active")

    def scalars(query):
        queries.append(query)
        return SimpleNamespace(all=lambda: rows) if len(queries) == 1 else [SimpleNamespace(**sub)]

    page = management.list_endpoints(SimpleNamespace(scalars=scalars), ACTOR, 0, 2)
    assert page["has_more"] and [row["subscriptions"] for row in page["endpoints"]] == [[], [sub]]
    assert len(queries) == 2 and "webhook_endpoints.url" not in str(queries[0])
    for query in queries:
        assert {"org", "dept"} <= {v for v in query.compile().params.values() if isinstance(v, str)}
    s.WebhookEndpointList.model_validate(page)


def test_destinations_and_keys_cannot_be_replaced_by_edits():
    for extra in ({"url": DESTINATION}, {"secret": "synthetic"}, {"state": "active"}):
        with pytest.raises(ValidationError):
            s.WebhookEndpointUpdate(name="Test", expected_revision=1, **extra)
    for grace in (-1, 86401, True):
        with pytest.raises(ValidationError):
            s.WebhookRotationInput(expected_revision=1, grace_seconds=grace)
    assert s.WebhookRotationInput(expected_revision=1).grace_seconds == 0


def test_key_lifecycle_and_disable(h, monkeypatch):
    from .api_command_cases import DATA_KEY_ATTR
    object.__setattr__(h.settings, DATA_KEY_ATTR, "17" * 32)
    monkeypatch.setattr(webhooks, "validate_url", lambda url: url)
    client = h.client("admin")
    bound = organisation_engine(h.app.state.engine, h.seed["organisation_id"])
    with transaction(bound, write=True) as db:
        sibling = m.Department(organisation_id=h.seed["organisation_id"], name="Sibling")
        db.add(sibling)
        db.flush()
        db.add(m.WebhookEndpoint(organisation_id=sibling.organisation_id, department_id=sibling.id,
                                 name="Foreign", url=DESTINATION))
        db.add(m.PublicEventCatalog(event_type="synthetic", version=1, schema_json={"type": "object"}))
    created = client.post(ENDPOINTS, json={"name": "Sink", "url": DESTINATION})
    assert created.status_code == 200 and "no-store" in created.headers["cache-control"]
    endpoint = created.json()["endpoint"]
    path = f"{ENDPOINTS}/{endpoint['id']}"
    keys = [created.json()["secret"]]
    subscription = {"event_type": "synthetic", "catalog_version": 1, "expected_revision": 0}
    saved = client.post(path + "/subscriptions", json=subscription).json()
    assert saved["state"] == "active"
    assert client.post(path + "/subscriptions", json=subscription).status_code == 409
    for revision in (1, 2, 3):
        rotation = {"expected_revision": revision, "grace_seconds": 180 if revision < 3 else 0}
        reply = client.post(path + "/rotate", json=rotation)
        assert reply.status_code == 200 and "no-store" in reply.headers["cache-control"]
        keys.append(reply.json()["secret"])
        assert len(set(keys)) == len(keys)
        with transaction(bound) as db:
            row = db.get(m.WebhookEndpoint, endpoint["id"])
            versions = webhooks.active_versions(db, [row])[row.id]
            active = [decrypt_secret(v.secret_ciphertext, f"webhook:{row.id}:{v.revision}", h.settings) for v in versions]
            assert active == ([keys[-1], keys[-2]] if revision < 3 else [keys[-1]])
    listed = h.get("auditor", ENDPOINTS)
    assert [row["id"] for row in listed["endpoints"]] == [endpoint["id"]]
    assert listed["endpoints"][0]["subscriptions"] == [saved]
    disabled = client.request("DELETE", path, json={"expected_revision": 4}).json()
    assert disabled["state"] == "disabled" and disabled["subscriptions"][0]["state"] == "disabled"
    for action in ("rotate", "ping"):
        assert client.post(path + "/" + action, json={"expected_revision": 5}).status_code == 409
    with transaction(bound) as db:
        assert not webhooks.active_versions(db, [row])
        audit = [(a.reason, a.detail) for a in db.scalars(select(m.AuditEvent).where(m.AuditEvent.action.like("webhook.%")))]
        assert len(audit) == 6
        assert all(value not in str((audit, listed, disabled)) for value in [*keys, "private-path", "sink.example.test"])
