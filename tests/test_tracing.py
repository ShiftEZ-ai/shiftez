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
    assert parse_tracestate("a=" + "x" * 257) is None
    assert parse_tracestate("a=one," + "x" * 512) is None


def test_trace_context_and_log_redaction():
    token = bind_trace(traceparent="00-" + "a" * 32 + "-" + "b" * 16 + "-01",
                       request_id="request-1")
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


def test_command_kind_from_request_context_enriches_internal_logs():
    token = bind_trace(request_id="request-1")
    try:
        update_trace(command_kind="workspace.create")
        record = logging.makeLogRecord({
            "name": "rota.db", "levelno": logging.INFO, "levelname": "INFO",
            "msg": "write_attempt_started", "rate_limit_scope": "commands",
        })
        line = json.loads(JsonFormatter().format(record))
        assert line["correlation_id"] == "request-1"
        assert line["command_kind"] == "workspace.create"
        assert line["rate_limit_scope"] == "commands"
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


def test_housekeeping_clears_previous_organisation_trace_before_flush(monkeypatch):
    """Global housekeeping must not stamp organisation B with a completed A job."""
    from types import SimpleNamespace

    from apps.api import models as m
    from apps.api.models import capture_trace_metadata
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

    def write_organisation_b_outbox(_engine):
        row = m.Outbox(
            event_key="b-event", department_id="dept-b", kind="notification",
            payload={},
        )
        capture_trace_metadata(SimpleNamespace(new=[row]), None, None)
        rows.append(row)
        return set()

    monkeypatch.setattr(worker, "dispatch_pending", write_organisation_b_outbox)
    monkeypatch.setattr(
        push_delivery, "dispatch_pending", lambda *args, **kwargs: set(),
    )

    with trace_context({"trace_id": "a" * 32, "span_id": "b" * 16,
                        "organisation_id": "org-a", "actor_id": "actor-a"}):
        worker.housekeeping(object(), object())

    assert rows
    assert rows[0].payload == {}


def test_outbox_trace_metadata_does_not_mutate_business_payload():
    from types import SimpleNamespace

    from apps.api import models as m
    from apps.api.models import capture_trace_metadata

    row = m.Outbox(
        event_key="trace-event", department_id="dept-a", kind="notification",
        payload={"action": "notify"},
    )
    with trace_context({"trace_id": "a" * 32, "span_id": "b" * 16,
                        "organisation_id": "org-a", "actor_id": "actor-a"}):
        capture_trace_metadata(SimpleNamespace(new=[row]), None, None)

    assert row.payload == {"action": "notify"}
    assert row.trace_metadata == {
        "trace_id": "a" * 32, "span_id": "b" * 16,
        "organisation_id": "org-a", "actor_id": "actor-a",
    }


def test_job_trace_metadata_does_not_mutate_frozen_input_snapshot():
    from types import SimpleNamespace

    from apps.api import models as m
    from apps.api.models import capture_trace_metadata

    row = m.Job(input_snapshot={"fingerprint": "frozen"}, trace_metadata=None)
    with trace_context({"trace_id": "a" * 32, "span_id": "b" * 16,
                        "organisation_id": "org-a", "actor_id": "actor-a"}):
        capture_trace_metadata(SimpleNamespace(new=[row]), None, None)

    assert row.input_snapshot == {"fingerprint": "frozen"}
    assert row.trace_metadata["organisation_id"] == "org-a"


def test_formatter_keeps_explicit_correlation_without_injecting_it_into_unrelated_records():
    token = bind_trace(traceparent="00-" + "a" * 32 + "-" + "b" * 16 + "-01",
                       request_id="request-1")
    try:
        implicit = json.loads(JsonFormatter().format(logging.makeLogRecord({
            "name": "test", "levelno": logging.INFO, "levelname": "INFO", "msg": "db"})))
        explicit = json.loads(JsonFormatter().format(logging.makeLogRecord({
            "name": "test", "levelno": logging.INFO, "levelname": "INFO", "msg": "request",
            "correlation_id": "request-1"})))
    finally:
        reset_trace(token)

    assert "correlation_id" not in implicit
    assert explicit["correlation_id"] == "request-1"
