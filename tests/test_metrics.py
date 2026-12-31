from fastapi import Request
from fastapi.testclient import TestClient

from apps.api.main import create_app
from apps.api.metrics import (
    REGISTRY,
    MetricsRegistry,
    metrics_token_matches,
    normalize_http_method,
    record_worker_job,
    record_worker_queue,
)
from apps.api.settings import Settings


def test_openmetrics_histogram_and_counter_output_is_stable():
    registry = MetricsRegistry(max_series=2)
    registry.register("sample_requests", "counter", ("route",))
    registry.register("sample_latency_seconds", "histogram", ("route",), buckets=(1, 2))
    registry.inc("sample_requests", labels={"route": "/health"})
    registry.observe("sample_latency_seconds", 1.5, labels={"route": "/health"})
    output = registry.render()
    assert "# TYPE sample_requests_total counter" in output
    assert 'sample_requests_total{route="/health"} 1' in output
    assert 'sample_latency_seconds_bucket{route="/health",le="2"} 1' in output
    assert 'sample_latency_seconds_bucket{route="/health",le="+Inf"} 1' in output
    assert "sample_latency_seconds_count{route=\"/health\"} 1" in output


def test_registry_bounds_series_and_redacts_untrusted_label_values():
    registry = MetricsRegistry(max_series=1)
    registry.register("tenant_requests", "counter", ("organisation_id",))
    registry.inc("tenant_requests", labels={"organisation_id": "org-a"})
    registry.inc("tenant_requests", labels={"organisation_id": "customer name and private note"})
    output = registry.render()
    assert "customer name and private note" not in output
    assert 'organisation_id="other"' in output


def test_registry_does_not_attribute_overflow_to_an_existing_organisation():
    registry = MetricsRegistry(max_series=1)
    registry.register("tenant_requests", "counter", ("organisation_id",))
    organisation_a = "00000000-0000-4000-8000-000000000001"
    organisation_b = "00000000-0000-4000-8000-000000000002"
    registry.inc("tenant_requests", labels={"organisation_id": organisation_a})
    registry.inc("tenant_requests", labels={"organisation_id": organisation_b})
    output = registry.render()
    assert f'organisation_id="{organisation_a}"}} 1' in output
    assert f'organisation_id="{organisation_a}"}} 2' not in output
    assert f'organisation_id="{organisation_b}"' not in output


def test_metrics_endpoint_requires_internal_bearer_token_and_has_openmetrics_content_type():
    settings = Settings(environment="test", database_url="sqlite:///:memory:",
                        metrics_token="synthetic-metrics-token-01234567890123456789")
    app = create_app(settings)
    with TestClient(app, base_url=settings.public_origin) as client:
        assert client.get("/metrics").status_code == 401
        assert client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401
        response = client.get("/metrics", headers={"Authorization": "Bearer synthetic-metrics-token-01234567890123456789"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain; version=0.0.4")
    assert "# TYPE http_requests_total counter" in response.text
    assert "Authorization" not in response.text


def test_metrics_endpoint_is_disabled_without_configured_token():
    settings = Settings(environment="test", database_url="sqlite:///:memory:")
    app = create_app(settings)
    with TestClient(app, base_url=settings.public_origin) as client:
        assert client.get("/metrics").status_code == 404


def test_metrics_auth_compares_encoded_bytes_and_fails_closed_for_non_ascii_text():
    token = "synthetic-metrics-token-01234567890123456789"  # noqa: S105
    assert metrics_token_matches(f"Bearer {token}", token)
    assert metrics_token_matches("Bearer café", "café")
    assert not metrics_token_matches("Bearer café", token)
    assert not metrics_token_matches("Bearer \ud800", token)
    assert not metrics_token_matches(f"Bearer {token}", "\ud800")


def test_metrics_endpoint_rejects_malformed_authorization_bytes_without_raising():
    settings = Settings(
        environment="test", database_url="sqlite:///:memory:",
        metrics_token="synthetic-metrics-token-01234567890123456789",  # noqa: S106
    )
    app = create_app(settings)
    route = next(
        route for route in app.routes if getattr(route, "path", None) == "/metrics"
    )
    for credential in (b"Bearer \xff", b"Bearer \xc3\xa9"):
        request = Request({"type": "http", "method": "GET", "path": "/metrics",
                           "headers": [(b"authorization", credential)]})
        assert route.endpoint(request).status_code == 401


def test_http_method_metrics_use_other_bucket_without_suppressing_known_methods(
    monkeypatch,
):
    from apps.api import metrics

    registry = MetricsRegistry(max_series=2)
    registry.register(
        "http_requests", "counter",
        ("method", "route", "status_class", "organisation_id"),
    )
    registry.register(
        "http_request_duration_seconds", "histogram",
        ("method", "route", "status_class"),
    )
    monkeypatch.setattr(metrics, "REGISTRY", registry)

    assert normalize_http_method("GET") == "GET"
    assert normalize_http_method("custom-method") == "OTHER"
    for index in range(500):
        metrics.observe_request(
            method=f"ATTACKER-{index}", route="/health/live", status=405, duration=0.01,
        )
    metrics.observe_request(
        method="GET", route="/health/live", status=405, duration=0.01,
    )

    output = registry.render()
    assert 'method="OTHER"' in output
    assert 'method="GET"' in output
    assert 'method="ATTACKER-' not in output
    assert output.count('http_requests_total{') == 2


def test_worker_metrics_use_only_kind_outcome_and_organisation_id_labels():
    record_worker_queue(3, 4.5)
    record_worker_job("validation", 0.2, "succeeded", "00000000-0000-4000-8000-000000000001", attempts=2)
    output = REGISTRY.render()
    assert 'worker_queue_depth{queue="jobs"} 3' in output
    assert 'worker_queue_age_seconds{queue="jobs"} 4.5' in output
    assert 'worker_job_attempts_total{kind="validation",outcome="succeeded",organisation_id="00000000-0000-4000-8000-000000000001"} 2' in output
    assert "customer" not in output
