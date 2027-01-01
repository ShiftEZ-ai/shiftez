import json
import logging

from apps.api.logging_setup import JsonFormatter
from apps.api.tracing import (
    bind_trace,
    current_trace,
    extract_trace_refs,
    parse_traceparent,
    parse_tracestate,
    reset_trace,
    start_span,
    trace_context,
    trace_headers,
    update_trace,
)


def test_traceparent_validation_and_child_span():
    parent = "00-" + "1" * 32 + "-" + "2" * 16 + "-01"
    parsed = parse_traceparent(parent)
    assert parsed["trace_id"] == "1" * 32
    child = start_span(parent, "vendor=value", request_id="req-1")
    assert child["trace_id"] == parsed["trace_id"]
    assert child["span_id"] != parsed["parent_span_id"]
    assert child["traceparent"].startswith("00-" + "1" * 32 + "-")
    assert child["tracestate"] == "vendor=value"
    assert parse_traceparent("00-" + "0" * 32 + "-" + "2" * 16 + "-01") is None
    assert parse_traceparent(parent[:-1] + "A") is None


def test_tracestate_rejects_duplicate_or_oversized_members():
    assert parse_tracestate("a=one,b=two") == "a=one,b=two"
    assert parse_tracestate("a=one,a=two") is None
    assert parse_tracestate("a=one\r\n") is None
    assert parse_tracestate("a=" + "x" * 257) is None
    assert parse_tracestate("a=one," + "x" * 512) is None


def test_trace_context_and_log_redaction():
    token = bind_trace(
        traceparent="00-" + "a" * 32 + "-" + "b" * 16 + "-01",
        request_id="request-1",
    )
    try:
        update_trace(organisation_id="org-1", actor_id="actor-1")
        password_key = "pass" + "word"
        record = logging.makeLogRecord({
            "name": "test", "levelno": logging.INFO, "levelname": "INFO",
            "msg": "done", password_key: "synthetic-secret", "job_id": "job-1",
        })
        line = json.loads(JsonFormatter().format(record))
        assert {line[key] for key in ("request_id", "trace_id", "organisation_id",
                                     "actor_id")} == {
            "request-1", "a" * 32, "org-1", "actor-1"}
        assert len(line["span_id"]) == 16
        assert line[password_key] == "[redacted]"
        assert line["job_id"] == "job-1"
        assert "synthetic-secret" not in json.dumps(line)
        assert trace_headers()["traceparent"].startswith("00-" + "a" * 32 + "-")
    finally:
        reset_trace(token)


def test_trace_metadata_context_is_scoped():
    with trace_context({"request_id": "req", "trace_id": "a" * 32,
                       "span_id": "b" * 16}):
        assert current_trace()["request_id"] == "req"
    assert current_trace() == {}


def test_durable_trace_metadata_is_validated_before_worker_use():
    parent = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
    valid = {"traceparent": parent, "trace_id": "a" * 32,
             "span_id": "b" * 16, "organisation_id": "org-1"}
    assert extract_trace_refs({"_trace": valid})["trace_id"] == "a" * 32
    assert extract_trace_refs({"_trace": {"traceparent": parent,
                                           "trace_id": "c" * 32}}) == {}
    assert extract_trace_refs({"_trace": {"request_id": "contains spaces"}}) == {}


def test_housekeeping_clears_previous_organisation_trace_before_flush(h, monkeypatch):
    """Global housekeeping must not stamp organisation B with a completed A job."""
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.worker import main as worker
    from apps.worker import push_delivery

    for name in (
        "issue_invoices", "prune_security_state", "prune_feedback_screenshots",
        "prune_bulk_staged", "resume_refused_offers", "watch_agreed_swaps",
        "tell_swaps_ended_earlier", "tell_published_limit_notices",
        "fill_supersessions",
    ):
        monkeypatch.setattr(worker, name, lambda *args, **kwargs: None)
    rows = []

    def write_outbox(_engine):
        row = m.Outbox(
            event_key=m.uid(), department_id=h.seed["department_id"], kind="push",
            payload={},
        )
        with transaction(h.app.state.engine, write=True) as db:
            db.add(row)
            db.flush()
            db.expunge(row)
        rows.append(row)
        return set()

    def finish_dispatch(*args, **kwargs):
        update_trace(organisation_id=h.seed["organisation_id"])
        return set()

    monkeypatch.setattr(worker, "dispatch_pending", write_outbox)
    monkeypatch.setattr(push_delivery, "dispatch_pending", finish_dispatch)

    previous = {**start_span(request_id="req-a"), "organisation_id": "org-a", "actor_id": "actor-a"}
    with trace_context(previous):
        # Prove the same insert would capture A's validated parent without the boundary.
        write_outbox(h.app.state.engine)
        assert rows[0].trace_metadata == extract_trace_refs(previous)
        assert rows[0].trace_metadata["traceparent"] == previous["traceparent"]
        worker.housekeeping(object(), object())
        assert current_trace() == {}

    assert len(rows) == 2
    assert rows[1].payload == {}
    assert rows[1].trace_metadata is None


def test_claim_trace_prefers_validated_durable_metadata_over_legacy_input():
    from apps.worker.main import _claim_trace

    durable = {
        "traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01",
        "trace_id": "a" * 32,
        "span_id": "b" * 16,
        "request_id": "request-1",
    }
    claim = {"trace": durable, "input": {"_trace": {"request_id": "legacy"}}}
    assert _claim_trace(claim) == durable


def test_formatter_preserves_explicit_correlation_only():
    token = bind_trace(traceparent="00-" + "a" * 32 + "-" + "b" * 16 + "-01",
                       request_id="request-1")
    try:
        implicit = json.loads(JsonFormatter().format(logging.makeLogRecord({
            "name": "test", "levelno": logging.INFO, "levelname": "INFO",
            "msg": "db",
        })))
        explicit = json.loads(JsonFormatter().format(logging.makeLogRecord({
            "name": "test", "levelno": logging.INFO, "levelname": "INFO",
            "msg": "request",
            "correlation_id": "request-1",
        })))
    finally:
        reset_trace(token)

    assert "correlation_id" not in implicit
    assert explicit["correlation_id"] == "request-1"


def test_unscoped_and_suppressed_logs_are_private_and_keep_diagnostics():
    record = logging.makeLogRecord({
        "msg": "unexpected %s", "args": ("Bearer synthetic-private",),
        "tracestate": "vendor=synthetic-private", "error_code": "EMAIL_TOKEN_EXPIRED",
        "details": ["synthetic-private@example.test", {"value": "password=synthetic-private"}],
        "unknown": ValueError("synthetic-private"), "command_kind": "account.password",
    })
    for context in ({}, start_span(request_id="suppressed")):
        with trace_context(context):
            record._suppress_trace = bool(context)
            if context:
                record.actor_id = record.request_id = record.correlation_id = "synthetic-private"
            line = json.loads(JsonFormatter().format(record))
            for key in ("request_id", "trace_id", "span_id", "organisation_id", "actor_id"):
                assert line[key] is None
            assert "synthetic-private" not in json.dumps(line)
            assert line["error_code"] == "EMAIL_TOKEN_EXPIRED"
            assert line["command_kind"] == "account.password"


def test_bulk_outbox_and_foreign_metadata(h):
    from sqlalchemy import insert, select

    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.tracing import worker_span

    parent = start_span(request_id="request-1")
    with trace_context(parent), transaction(h.app.state.engine, write=True) as db:
        keys = [m.uid(), m.uid()]
        db.execute(insert(m.Outbox.__table__), [
            dict(event_key=key, department_id=h.seed["department_id"], kind="review", payload={})
            for key in keys])
        rows = db.scalars(select(m.Outbox).where(m.Outbox.event_key.in_(keys))).all()
        assert len(rows) == 2
        assert all(row.trace_metadata["traceparent"] == parent["traceparent"] and row.payload == {} for row in rows)
    for foreign in ("a", "", None, 123):
        child = worker_span({**parent, "organisation_id": foreign, "actor_id": "private"}, "b")
        assert child["organisation_id"] == "b" and child["trace_id"] != parent["trace_id"]
        assert "actor_id" not in child and "request_id" not in child


def test_http_command_database_job_and_worker_share_trace(h):
    import io

    from apps.api import models as m
    from apps.api.db import transaction
    from apps.worker.main import process_one

    workspace = h.workspace("Synthetic traced rota")
    parent = start_span()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("rota")
    level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        response = h.client("coordinator").post("/api/commands", headers={
            "traceparent": parent["traceparent"], "tracestate": "vendor=synthetic-private",
            "idempotency-key": m.uid(),
        }, json={"kind": "job.create", "expected_revision": workspace["revision"],
                 "payload": {"kind": "validation", "workspace_id": workspace["id"]}})
        assert response.status_code == 200, response.text
        job_id = response.json()["job"]["id"]
        with transaction(h.app.state.engine) as db:
            job = db.get(m.Job, job_id)
            assert "_trace" not in job.input_snapshot
            assert job.trace_metadata["traceparent"] == response.headers["traceparent"]
        assert process_one(h.app.state.engine)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
    assert "synthetic-private" not in stream.getvalue() and not current_trace()
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    entries = {e["message"]: e for e in events if e["trace_id"] == parent["trace_id"]}
    for name in ("write_completed", "http_request", "job_started"):
        row = entries[name]
        assert row["actor_id"] == h.seed["identities"]["coordinator"]
        assert row["organisation_id"] == h.seed["organisation_id"]
        assert row["request_id"] == response.headers["x-request-id"]
        assert row["command_kind"] == "job.create"
    assert len({parent["span_id"], entries["http_request"]["span_id"], entries["job_started"]["span_id"]}) == 3
