import json
import logging

from apps.api.logging_setup import JsonFormatter
from apps.api.metrics import MetricsRegistry
from apps.api.tracing import format_traceparent, parse_traceparent, trace_context, current_trace


def test_traceparent_validation_and_child_span():
    parent = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
    parsed = parse_traceparent(parent)
    assert parsed["trace_id"] == "a" * 32
    assert parse_traceparent("00-" + "0" * 32 + "-" + "b" * 16 + "-01") is None
    assert parse_traceparent("not-a-traceparent") is None
    with trace_context(traceparent=parent, correlation_id="request-1"):
        assert current_trace()["trace_id"] == "a" * 32
        assert current_trace()["correlation_id"] == "request-1"
    assert format_traceparent("a" * 32, "c" * 16) == "00-" + "a" * 32 + "-" + "c" * 16 + "-01"


def test_metrics_prometheus_and_snapshot_are_bounded():
    registry = MetricsRegistry()
    registry.inc("shiftez_http_requests_total", method="GET", route="/api/items/{id}", status_class="2xx")
    registry.observe("shiftez_http_request_duration_seconds", .02, route="/api/items/{id}")
    assert "shiftez_http_requests_total" in registry.prometheus()
    assert registry.snapshot()["histograms"][0]["count"] == 1


def test_json_log_includes_release_environment_and_trace_context(monkeypatch):
    monkeypatch.setenv("ROTA_ENV", "test")
    with trace_context(traceparent="00-" + "a" * 32 + "-" + "b" * 16 + "-01", correlation_id="corr-1"):
        record = logging.LogRecord("test", logging.INFO, __file__, 1, "hello", (), None)
        payload = json.loads(JsonFormatter().format(record))
    assert payload["service"] == "api"
    assert payload["env"] == "test"
    assert payload["trace_id"] == "a" * 32
    assert payload["correlation_id"] == "corr-1"
