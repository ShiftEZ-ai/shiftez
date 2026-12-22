"""Observability: W3C trace context, structured JSON logging, RED/solver metrics and job-phase telemetry."""
from datetime import timedelta
import json
import logging
import pytest
from starlette.testclient import TestClient

from apps.api import metrics, models as m
from apps.api.db import transaction
from apps.api.logging_setup import (
    CallbackSecretsFilter, JsonFormatter, _sanitize_for_otlp, configure_logging, forward_span, validate_otlp_endpoint,
)
from apps.api.main import create_app
from apps.api.serialization import record as serialize_record
from apps.api.settings import Settings
from apps.api.tracing import current_trace, format_traceparent, parse_traceparent, trace_context
from apps.worker.main import _record_attempt


def test_traceparent_validation_and_child_span():
    parent = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
    parsed = parse_traceparent(parent)
    assert parsed["trace_id"] == "a" * 32
    assert parse_traceparent("00-" + "0" * 32 + "-" + "b" * 16 + "-01") is None
    assert parse_traceparent("00-" + "a" * 32 + "-" + "0" * 16 + "-01") is None
    assert parse_traceparent("not-a-traceparent") is None
    with trace_context(traceparent=parent, correlation_id="request-1"):
        active = current_trace()
        assert active["trace_id"] == "a" * 32
        assert active["span_id"] != "b" * 16
        assert active["correlation_id"] == "request-1"
    assert format_traceparent("a" * 32, "c" * 16) == "00-" + "a" * 32 + "-" + "c" * 16 + "-01"


def test_metrics_prometheus_and_snapshot_are_bounded():
    registry = metrics.MetricsRegistry()
    registry.inc("shiftez_http_requests_total", method="GET", route="/api/items/{id}", status_class="2xx")
    registry.observe("shiftez_http_request_duration_seconds", 0.02, route="/api/items/{id}")
    prom = registry.prometheus(extra_gauges=[{"name": "shiftez_outbox_due", "labels": {}, "value": 3}])
    assert 'shiftez_http_requests_total{method="GET",route="/api/items/{id}",status_class="2xx"} 1' in prom
    assert "shiftez_outbox_due 3" in prom
    assert registry.gauges == {}
    snap = registry.snapshot(extra_gauges=[{"name": "shiftez_outbox_due", "labels": {}, "value": 3}])
    assert snap["histograms"][0]["count"] == 1
    assert any(g["name"] == "shiftez_outbox_due" and g["value"] == 3 for g in snap["gauges"])


def test_json_log_includes_service_release_env_trace_and_redacts_callbacks(monkeypatch):
    monkeypatch.setenv("ROTA_ENV", "test")
    with trace_context(traceparent="00-" + "a" * 32 + "-" + "b" * 16 + "-01", correlation_id="corr-1"):
        rec = logging.LogRecord("test", logging.INFO, __file__, 1, "GET /auth/callback?code=secret&state=xyz", (), None)
        assert CallbackSecretsFilter().filter(rec)
        payload = json.loads(JsonFormatter().format(rec))
    assert payload["service"] in {"api", "worker"}
    assert payload["release"]
    assert payload["env"] == "test"
    assert payload["trace_id"] == "a" * 32
    assert payload["correlation_id"] == "corr-1"
    assert "secret" not in payload["message"]
    assert "/auth/callback?[redacted]" in payload["message"]


def test_otlp_endpoint_validation_rejects_metadata_and_private_ips(monkeypatch):
    import apps.api.logging_setup as ls
    monkeypatch.setattr(ls, "_otlp_started", False)
    monkeypatch.setattr(ls, "_otlp_queue", None)
    for bad in ("http://169.254.169.254/v1/logs", "http://metadata.google.internal/v1/logs", "http://10.0.0.5:4318/v1/logs", "ftp://127.0.0.1/v1/logs"):
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", bad)
        with pytest.raises(RuntimeError):
            configure_logging(service="api")
    assert forward_span("noop") is False


def test_http_middleware_traceparent_and_server_correlation(h):
    client = TestClient(h.app, base_url=h.settings.public_origin)
    parent = "00-" + "d" * 32 + "-" + "e" * 16 + "-01"
    resp = client.get("/health/live", headers={"traceparent": parent, "X-Correlation-ID": "forged-client-id"})
    assert resp.status_code == 200
    echoed = parse_traceparent(resp.headers.get("traceparent"))
    assert echoed is not None
    assert echoed["trace_id"] == "d" * 32
    assert echoed["span_id"] != "e" * 16
    assert resp.headers.get("X-Correlation-ID")
    assert resp.headers.get("X-Correlation-ID") != "forged-client-id"

    bad = client.get("/health/live", headers={"traceparent": "invalid-header"})
    assert bad.status_code == 200
    assert parse_traceparent(bad.headers.get("traceparent")) is not None


def test_system_metrics_rbac_build_and_prometheus_format(h):
    for denied in ("staff", "coordinator", "admin"):
        r = h.client(denied).get("/api/system/metrics")
        assert r.status_code == 403, f"{denied} should be denied /api/system/metrics"

    data = h.get("operator", "/api/system/metrics")
    assert "counters" in data and "gauges" in data and "histograms" in data
    assert data["build"]["release"]
    assert "worker_liveness" in data["worker"]
    assert isinstance(data["worker"]["active_releases"], list)
    # Department-scoped scrape gauges must never pollute global shared registry gauges.
    assert not any(name in {"shiftez_worker_jobs", "shiftez_outbox_due", "shiftez_workers_live"} for name, _ in metrics.REGISTRY.gauges)

    prom = h.client("operator").get("/api/system/metrics?format=prometheus")
    assert prom.status_code == 200
    assert "text/plain" in prom.headers["content-type"]
    assert "shiftez_http_requests_total" in prom.text
    assert "shiftez_outbox_due" in prom.text

    # Unconfigured /metrics must return 404 (never publicly exposed).
    assert TestClient(h.app, base_url=h.settings.public_origin).get("/metrics").status_code == 404


def test_metrics_endpoint_bearer_token_auth(tmp_path):
    db_path = tmp_path / "metrics.db"
    settings = Settings(environment="test", database_url=f"sqlite:///{db_path}", rota_metrics_token="top-secret-token-123")
    app = create_app(settings=settings)
    with TestClient(app, base_url=settings.public_origin) as client:
        assert client.get("/metrics").status_code == 401
        assert client.get("/metrics", headers={"Authorization": "Bearer wrong-token"}).status_code == 401
        ok = client.get("/metrics", headers={"Authorization": "Bearer top-secret-token-123"})
        assert ok.status_code == 200
        assert "shiftez_http_requests_total" in ok.text


def test_job_and_outbox_trace_propagation_stripping_and_phase_timings(h):
    engine = h.app.state.engine
    ws = h.command("coordinator", "workspace.create", {
        "name": "Trace Test Rota", "starts_on": "2026-06-01", "ends_on": "2026-06-08",
    })["workspace"]
    parent = "00-" + "1" * 32 + "-" + "2" * 16 + "-01"
    now = m.now()
    with trace_context(traceparent=parent, correlation_id="corr-origin-42"):
        with transaction(engine, write=True) as db:
            job = m.Job(
                department_id=h.seed["department_id"],
                workspace_id=ws["id"],
                kind="generation",
                status="failed",
                requested_by=h.seed["identities"]["coordinator"],
                input_fingerprint="f" * 64,
                input_snapshot={"secret_customer_note": "do not expose"},
                created_at=now - timedelta(seconds=12),
                started_at=now - timedelta(seconds=10),
                completed_at=now - timedelta(seconds=2),
                attempts=1,
                worker_id="worker-1",
                error_code="SOLVER_TIMEOUT",
                progress={"stage": "solving", "phase_timings": {"request_preparation_seconds": 1.25, "solve_seconds": 6.5}},
            )
            outbox = m.Outbox(
                department_id=h.seed["department_id"],
                event_key="trace-test-event-1",
                kind="announcement",
                payload={"title": "Private notice"},
            )
            db.add_all([job, outbox])
            db.flush()
            _record_attempt(job, release="v9.9.9-test")
            db.flush()
            job_id = job.id
            public_job = serialize_record(job)
            public_outbox = serialize_record(outbox)

    # Public serialization must strip internal trace & phase metadata.
    assert "_trace" not in (public_job.get("read_metadata") or {})
    assert "phase_timings" not in (public_job.get("read_metadata") or {})
    assert "_trace" not in (public_outbox.get("payload") or {})

    # Operations view surfaces redacted phase timings and trace/correlation references for operators.
    ops = h.get("operator", "/api/operations")
    failed = next(item for item in ops["failed_jobs"] if item["id"] == job_id)
    assert failed["release"] == "v9.9.9-test"
    assert failed["correlation_id"] == "corr-origin-42"
    assert failed["trace_id"] == "1" * 32
    assert failed["phase_timings"]["queue_wait_ms"] == pytest.approx(2000.0, abs=50.0)
    assert failed["phase_timings"]["preparation_ms"] == pytest.approx(1250.0, abs=1.0)
    assert failed["phase_timings"]["search_ms"] == pytest.approx(6500.0, abs=1.0)
    assert failed["phase_timings"]["total_ms"] == pytest.approx(8000.0, abs=50.0)
    assert "secret_customer_note" not in json.dumps(failed)


def test_http_method_label_is_bounded_and_prometheus_has_type_headers():
    metrics.REGISTRY.reset()
    for i in range(25):
        metrics.record_http(f"CUSTOM_{i}", "/health/live", 200, 0.01)
    prom = metrics.prometheus()
    assert "# TYPE shiftez_http_requests_total counter" in prom
    assert 'method="OTHER"' in prom
    assert "CUSTOM_0" not in prom


def test_auditor_metrics_exclude_global_cross_org_series_and_non_ascii_token_returns_401(h, tmp_path):
    auditor_data = h.get("auditor", "/api/system/metrics")
    assert auditor_data["counters"] == []
    assert auditor_data["histograms"] == []
    assert any(g["name"] == "shiftez_outbox_due" for g in auditor_data["gauges"])

    op_data = h.get("operator", "/api/system/metrics")
    assert op_data["counters"]  # platform operator receives process-wide RED counters

    db_path = tmp_path / "metrics_non_ascii.db"
    settings = Settings(environment="test", database_url=f"sqlite:///{db_path}", rota_metrics_token="secret-tok")
    app = create_app(settings=settings)
    with TestClient(app, base_url=settings.public_origin) as client:
        # Non-ASCII latin-1 bearer header bytes must return 401 cleanly, never 500 TypeError.
        r = client.get("/metrics", headers=[(b"authorization", b"Bearer \xe9\xe9")])
        assert r.status_code == 401


def test_otlp_normalization_allow_private_and_stack_redaction():
    assert validate_otlp_endpoint("http://127.0.0.1:4318") == "http://127.0.0.1:4318/v1/logs"
    assert validate_otlp_endpoint("http://10.0.0.5:4318", allow_private=True) == "http://10.0.0.5:4318/v1/logs"
    with pytest.raises(RuntimeError):
        validate_otlp_endpoint("http://169.254.169.254/v1/logs", allow_private=True)
    sanitized = _sanitize_for_otlp(json.dumps({"message": "boom", "stack": "Traceback secret", "level": "ERROR"}))
    assert "stack" not in sanitized
    assert sanitized["message"] == "boom"
