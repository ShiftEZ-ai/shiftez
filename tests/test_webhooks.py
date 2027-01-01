import hashlib
import hmac
import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from apps.api.services import webhooks
from apps.api.errors import Problem
from apps.worker import webhook_delivery


def test_webhook_signature_uses_timestamp_dot_canonical_payload():
    payload = {"type": "rota.changed", "data": {"b": 2, "a": 1}}
    timestamp = 1_700_000_000
    expected = hmac.new(b"secret", f"{timestamp}.".encode() + json.dumps(
        payload, separators=(",", ":"), sort_keys=True).encode(), hashlib.sha256).hexdigest()
    assert webhooks.sign_payload("secret", timestamp, payload) == f"v1={expected}"


def test_webhook_url_rejects_non_https_and_private_dns(monkeypatch):
    with pytest.raises(Problem):
        webhooks.validate_url("http://example.test/hook")
    monkeypatch.setattr(webhooks.oidc.socket, "getaddrinfo", lambda *args, **kwargs: [
        (2, 1, 6, "", ("127.0.0.1", 443)),
    ])
    with pytest.raises(Problem):
        webhooks.validate_url("https://example.test/hook")


def test_webhook_url_rejects_dns_rebinding_answer_set(monkeypatch):
    monkeypatch.setattr(webhooks.oidc.socket, "getaddrinfo", lambda *args, **kwargs: [
        (2, 1, 6, "", ("93.184.216.34", 443)),
        (2, 1, 6, "", ("169.254.169.254", 443)),
    ])
    with pytest.raises(Problem):
        webhooks.validate_url("https://example.test/hook")


def test_webhook_ping_is_ephemeral_and_does_not_invent_subscription_fk(monkeypatch):
    actor = SimpleNamespace(department_id="department-1", organisation_id="org-1", identity_id="identity-1")
    endpoint = SimpleNamespace(id="endpoint-1", revision=1, state="active")
    sent, committed = [], []
    db = SimpleNamespace(scalar=lambda _q: endpoint, add=committed.append)

    def retry(_bound, record):
        record(SimpleNamespace(scalar=db.scalar, add=lambda _row: None))
        return record(db)

    def post(_endpoint, _versions, _settings, key, payload):
        sent.append((key, payload))
        return 204, "delivered", 1

    monkeypatch.setattr(webhooks, "transaction", lambda _engine: nullcontext(db))
    monkeypatch.setattr(webhooks, "organisation_engine", lambda engine, _org: engine)
    monkeypatch.setattr(webhooks, "active_versions", lambda *_args: {})
    monkeypatch.setattr(webhooks, "send", post)
    monkeypatch.setattr(webhooks, "retry_write", retry)
    result = webhooks.ping(object(), lambda _db: actor, endpoint.id, object())
    assert result == {"status": "delivered", "http_status": 204}
    assert len(sent) == 1 and sent[0][0].startswith("ping:endpoint-1:")
    assert sent[0][1]["type"] == "webhook.test" and "subscription_id" not in sent[0][1]
    assert [row.action for row in committed] == ["webhook.endpoint.ping"]
    endpoint.state = "disabled"
    with pytest.raises(Problem, match="disabled"):
        webhooks.ping(object(), lambda _db: actor, endpoint.id, object())
    assert len(sent) == 1


def test_webhook_public_projection_drops_internal_fields_and_projects_nested_values():
    schema = {
        "type": "object",
        "properties": {
            "request_id": {"type": "string"},
            "person": {"type": "object", "properties": {"id": {"type": "string"}}},
            "items": {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}}}},
        },
    }
    value = {"request_id": "request-1", "internal_reason": "private", "person": {"id": "person-1", "name": "private"},
             "items": [{"id": "item-1", "secret": "private"}]}

    assert webhooks._project_public_data(value, schema) == {
        "request_id": "request-1", "person": {"id": "person-1"}, "items": [{"id": "item-1"}],
    }
    assert webhooks._project_public_data({"open": True, "internal_reason": "private"}, {"type": "object"}) == {}


def test_webhook_projection_requires_explicit_fields_and_matching_types_at_every_depth():
    row = {"type": "object", "additionalProperties": True, "properties": {
        "ids": {"type": "array", "items": {"type": "integer"}},
        "untyped": {"type": "array"}, "unknown": {}, "label": {"type": "string"},
        "enabled": {"type": "boolean"}, "score": {"type": "number"}, "end": {"type": "null"},
    }}
    schema = {"type": "object", "additionalProperties": True, "properties": {
        "rows": {"type": "array", "items": row}, "wrong": {"type": "string"},
    }}
    private = {"internal": "private"}
    value = {**private, "wrong": [private], "rows": [
        "private", [private],
        {
            **private, "ids": [0, True, [private], private, "private", 2],
            "untyped": [private], "unknown": "private", "label": 1,
            "enabled": False, "score": 1.5, "end": None,
        },
        {"ids": "private", "label": "public", "enabled": 1, "score": True, "end": "private"},
    ]}
    assert webhooks._project_public_data(value, schema) == {
        "rows": [
            {"ids": [0, 2], "enabled": False, "score": 1.5, "end": None},
            {"label": "public"},
        ],
    }


def test_webhook_projection_keeps_only_declared_nested_arrays():
    numbers = {"type": "array", "items": {"type": "number"}}
    schema = {"type": "array", "items": numbers}
    value = [[1, 0.5, float("inf")], 2, [], [False, ["private"], 3]]
    assert webhooks._project_public_data(value, schema) == [[1, 0.5], [], [3]]


def test_webhook_worker_binds_each_discovered_organisation_before_pass(monkeypatch):
    engine = object()
    bound = object()
    seen = []
    monkeypatch.setattr(webhook_delivery, "_organisations", lambda _engine: ["org-1"])
    monkeypatch.setattr(webhook_delivery, "organisation_engine", lambda _engine, organisation_id: seen.append(organisation_id) or bound)
    monkeypatch.setattr(webhook_delivery, "_pass", lambda passed, _settings, _limit: seen.append(passed) or {"department-1"})

    assert webhook_delivery.dispatch_pending(engine, settings=object(), limit=1) == {"department-1"}
    assert seen == ["org-1", bound]
