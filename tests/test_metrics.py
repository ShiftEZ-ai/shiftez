from dataclasses import replace
from datetime import UTC, datetime, timedelta
from multiprocessing import get_context

import httpx
import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from sqlalchemy import event, update
from sqlalchemy.exc import TimeoutError as PoolTimeout

from apps.api import metrics, models as m
from apps.api.db import make_engine, transaction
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


@pytest.fixture
def small_registry(monkeypatch):
    registry = MetricsRegistry(max_series=14)  # Two HTTP details plus all scope/status rollups.
    for name, (kind, labels, buckets) in REGISTRY._definitions.items():
        registry.register(name, kind, labels, buckets=buckets)
    monkeypatch.setattr(metrics, "REGISTRY", registry)
    return registry


def test_http_method_metrics_use_other_bucket_without_suppressing_known_methods(small_registry):
    assert normalize_http_method("GET") == "GET"
    assert normalize_http_method("custom-method") == "OTHER"
    for index in range(500):
        metrics.observe_request(
            method=f"ATTACKER-{index}", route="/health/live", status=405, duration=0.01,
        )
    metrics.observe_request(
        method="GET", route="/health/live", status=405, duration=0.01,
    )

    output = small_registry.render()
    assert 'method="OTHER"' in output
    assert 'method="GET"' in output
    assert 'method="ATTACKER-' not in output
    assert output.count('http_requests_total{') == 2


def test_http_saturation_preserves_api_errors_and_latency_by_status_and_scope(small_registry):
    for index in range(50):
        metrics.observe_request(method="POST", route=f"/api/resource{index}", status=405, duration=1)
    for status in (100, 200, 300, 400, 503, 600):
        for route in ("/api/jobs", "/health"):
            metrics.observe_request(method="GET", route=route, status=status, duration=2)
    metrics.observe_request(method="PATCH", route="/api/tasks", status=500, duration=3)
    lines = small_registry.render().splitlines()
    for name in ("http_requests_total", "http_request_duration_seconds_count"):
        assert sum(line.startswith(name + "{") for line in lines) == small_registry._max_series
    labels = 'method="OTHER",route="/api/__overflow__",status_class="5xx"'
    assert f'http_requests_total{{{labels}}} 2' in lines
    assert f'http_request_duration_seconds_bucket{{{labels},le="2.5"}} 1' in lines
    assert f'http_request_duration_seconds_bucket{{{labels},le="+Inf"}} 2' in lines
    assert f'http_request_duration_seconds_sum{{{labels}}} 5' in lines
    assert 'http_requests_total{method="OTHER",route="/__overflow__",status_class="5xx"} 1' in lines
    assert 'http_requests_total{method="OTHER",route="/api/__overflow__",status_class="4xx"} 49' in lines


@pytest.mark.parametrize("sequence", [False, True])
def test_worker_retry_excludes_prior_phases_and_orderly_handovers(sequence):
    from apps.worker import main as worker

    job = m.Job(kind=worker.generation_sequence.KIND if sequence else "generation", attempts=3,
                result={"attempt_base": 3}, search_control={"attempts_before_requeue": 3}, read_metadata={})
    assert not worker.is_retry(job)
    job.attempts += 1
    job.read_metadata = worker.with_hand_over(job, 3, worker_id="worker", release=None, at=datetime(2026, 1, 1, tzinfo=UTC))
    assert not worker.is_retry(job)
    job.attempts += 1
    assert worker.is_retry(job)


def test_tenant_saturation_preserves_first_http_error_and_worker_failure_retry(small_registry):
    limit = small_registry._max_series
    for index, status in enumerate([200] * limit + [503], start=1):
        tenant = f"00000000-0000-4000-8000-{index:012d}"
        metrics.observe_request(method="GET", route="/api/jobs", status=status, duration=0.01, organisation_id=tenant)
        record_worker_job("validation", 0.2, "failed" if status == 503 else "succeeded", tenant, retry=True)

    output = small_registry.render().splitlines()
    assert 'http_requests_total{method="GET",route="/api/jobs",status_class="5xx"} 1' in output
    assert 'http_requests_total{method="GET",route="/api/jobs",status_class="2xx"} ' + str(limit) in output
    assert 'worker_retry_events_total{kind="validation",outcome="failed"} 1' in output
    assert 'worker_retry_events_total{kind="validation",outcome="succeeded"} ' + str(limit) in output
    assert [line for line in output if line.startswith("organisation_resource_requests_total{")] == [
        f'organisation_resource_requests_total{{organisation_id="00000000-0000-4000-8000-{index:012d}",route="/api/jobs"}} 1'
        for index in range(1, limit + 1)
    ]
    assert sum(line.startswith("worker_job_attempts_total{") for line in output) == limit


def test_worker_metrics_use_only_kind_outcome_and_organisation_id_labels(small_registry):
    record_worker_queue(3, 4.5)
    record_worker_job("validation", 0.2, "succeeded", "00000000-0000-4000-8000-000000000001")
    record_worker_job("validation", 0.2, "succeeded", "00000000-0000-4000-8000-000000000001", retry=True)
    output = small_registry.render()
    assert 'worker_queue_depth{queue="jobs"} 3' in output
    assert 'worker_queue_age_seconds{queue="jobs"} 4.5' in output
    assert 'worker_job_attempts_total{kind="validation",outcome="succeeded",organisation_id="00000000-0000-4000-8000-000000000001"} 2' in output
    assert 'worker_retry_events_total{kind="validation",outcome="succeeded"} 1' in output
    assert "customer" not in output
    record_worker_queue(0, None)
    assert 'worker_queue_age_seconds{queue="jobs"} 0' in small_registry.render()


def test_series_caps_are_independent_and_preserve_large_counter_precision():
    registry = MetricsRegistry(max_series=2)
    for name in ("requests", "retries"):
        registry.register(name, "counter", ("route",))
        for index in range(100):
            registry.inc(name, labels={"route": str(index)})
        registry.inc(name, 1234566, {"route": "0"})
        samples = [line for line in registry.render().splitlines() if line.startswith(name)]
        assert samples == [f'{name}_total{{route="0"}} 1234567', f'{name}_total{{route="1"}} 1']


def test_openmetrics_negotiation_and_duplicate_authorization_headers():
    token = "synthetic-metrics-token-01234567890123456789"
    settings = Settings(environment="test", database_url="sqlite:///:memory:", metrics_token=token)
    auth = ("Authorization", f"Bearer {token}")
    with TestClient(create_app(settings), base_url=settings.public_origin) as client:
        assert client.get("/metrics", headers=[auth, auth]).status_code == 401
        response = client.get("/metrics", headers=[auth, ("Accept", "application/openmetrics-text; version=1.0.0")])
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/openmetrics-text; version=1.0.0; charset=utf-8"
    assert response.text.endswith("# EOF\n")
    assert "# TYPE http_requests counter\n" in response.text
    assert "http_requests_total{" in response.text


def test_exhausted_pool_records_wait_on_timeout_and_omits_connection_startup(tmp_path, monkeypatch):
    registry = MetricsRegistry()
    registry.register("db_pool_checkout_wait_seconds", "histogram", ("pool",))
    monkeypatch.setattr(metrics, "REGISTRY", registry)
    settings = Settings(environment="test", db_pool_size=1, db_max_overflow=0, db_pool_timeout_seconds=1)
    engine = make_engine("sqlite:///" + str(tmp_path / "pool.db"), settings=settings)
    try:
        with engine.connect(), pytest.raises(PoolTimeout):
            engine.connect()
        output = registry.render()
        assert 'db_pool_checkout_wait_seconds_count{pool="default"} 2' in output
        assert 'db_pool_checkout_wait_seconds_bucket{pool="default",le="0.5"} 1' in output
    finally:
        engine.dispose()


def test_delivery_backlog_is_aggregated_once_without_private_fields_and_clears(h, monkeypatch):
    from apps.worker.metrics_server import refresh_worker_gauges

    registry = MetricsRegistry()
    for name, (kind, labels, buckets) in REGISTRY._definitions.items():
        registry.register(name, kind, labels, buckets=buckets)
    monkeypatch.setattr(metrics, "REGISTRY", registry)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        for index, (kind, state) in enumerate([
            ("email", "failed"), ("email", "failed"), ("push", "retry"),
            ("push_test", "failed"), ("email", "queued"), ("push", "sent"),
        ]):
            db.add(m.Outbox(department_id=h.seed["department_id"], kind=kind, state=state,
                            event_key=f"private-event-{index}", payload={"private": "message"}, last_error="private-error"))
    queries = []

    def capture(_conn, _cursor, statement, *_args):
        if "outbox" in statement.lower():
            queries.append(statement.lower())

    event.listen(engine, "before_cursor_execute", capture)
    try:
        refresh_worker_gauges(engine, "synthetic")
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    query, = queries
    assert "group by" in query
    assert all(field not in query for field in ("payload", "last_error", "event_key", "department_id"))
    output = registry.render()
    assert "private" not in output
    prefix = "worker_delivery_backlog{"
    assert [line for line in output.splitlines() if line.startswith(prefix)] == [
        'worker_delivery_backlog{channel="email",state="failed"} 2',
        'worker_delivery_backlog{channel="email",state="retry"} 0',
        'worker_delivery_backlog{channel="push",state="failed"} 0',
        'worker_delivery_backlog{channel="push",state="retry"} 1',
    ]
    with transaction(engine, write=True) as db:
        db.execute(update(m.Outbox).where(m.Outbox.event_key.startswith("private-event-")).values(state="sent"))
    refresh_worker_gauges(engine, "synthetic")
    assert [line.split()[-1] for line in registry.render().splitlines() if line.startswith(prefix)] == ["0"] * 4


def _worker_scrape(settings, pipe, instant):
    from apps.worker import main as worker
    from apps.worker.metrics_server import worker_metrics_server
    from packages.domain.time import pin_clock

    # Spawn does not inherit the harness's clock. A check must start before the heartbeat cutoff.
    pin_clock(instant)
    engine = make_engine(settings.database_url, settings=settings)
    try:
        worker.heartbeat(engine, ping=False)
        with worker_metrics_server(settings.metrics_token, engine, worker.WORKER_ID, port=0) as port:
            pipe.send(port)
            if pipe.recv() == "process":
                pipe.send(worker.process_one(engine, settings=settings, kinds=worker.CHECK_KINDS))
                pipe.recv()
    finally:
        engine.dispose()
        pipe.close()


def test_separate_worker_scrape_tracks_real_job_and_drained_queue(h):
    token = "synthetic-metrics-token-01234567890123456789"
    settings = replace(h.settings, metrics_token=token)
    draft = h.workspace()
    job = h.command("coordinator", "job.create", {"workspace_id": draft["id"], "kind": "validation"},
                    revision=draft["revision"])["job"]
    instant = m.now()
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Job, job["id"]).created_at = instant - timedelta(seconds=5)
    ctx = get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_worker_scrape, args=(settings, child, instant))
    process.start()
    child.close()
    try:
        port = parent.recv()
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10) as client:
            assert client.get("/metrics").status_code == 401
            client.headers["Authorization"] = f"Bearer {token}"
            before = client.get("/metrics").raise_for_status().text
            assert 'worker_queue_depth{queue="jobs"} 1' in before
            assert 'worker_queue_age_seconds{queue="jobs"} 0\n' not in before
            assert "worker_heartbeat_age_seconds " in before and "worker_heartbeat_age_seconds +Inf" not in before
            parent.send("process")
            assert parent.recv()
            after = client.get("/metrics").raise_for_status().text
            assert 'worker_queue_depth{queue="jobs"} 0' in after
            assert 'worker_queue_age_seconds{queue="jobs"} 0\n' in after
            assert 'worker_job_attempts_total{kind="validation",outcome="succeeded"' in after
            assert 'worker_job_duration_seconds_count{kind="validation"} 1' in after
            assert job["id"] not in after
    finally:
        if process.is_alive():
            parent.send("stop")
        parent.close()
        process.join(10)
        if process.is_alive():
            process.terminate()
            process.join()
    assert process.exitcode == 0
