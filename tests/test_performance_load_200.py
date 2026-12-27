from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.worker.main import heartbeat
from scripts.performance_load_200 import (
    RunState,
    SafetyRefusal,
    _poll_telemetry,
    percentile,
    saturation,
    session_headers,
    telemetry_sample,
    validate_plan,
)


def _plan(date: str = "2027-10-15") -> dict:
    return {
        "qa_data_id": "qa-2027-october-synthetic",
        "qa_date": date,
        "telemetry": {"path": "/api/operations"},
        "reads": [{"name": "home", "method": "GET", "path": "/api/home"}],
        "writes": [],
    }


def test_load_200_plan_refuses_december_and_reports_percentiles() -> None:
    with pytest.raises(SafetyRefusal):
        validate_plan(_plan("2027-12-01"))
    december_id = _plan()
    december_id["qa_data_id"] = "qa-2027-december-synthetic"
    with pytest.raises(SafetyRefusal):
        validate_plan(december_id)
    assert percentile([100.0, 200.0, 300.0, 400.0], 0.50) == 250.0
    assert percentile([], 0.99) is None


def _poll(h, role: str) -> RunState:
    """One poll of the real page, signed in the way a live run is."""
    token = h.client(role).cookies["rota_session"]
    state = RunState()

    async def poll() -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), headers=session_headers(token)) as client:
            await _poll_telemetry(client, h.settings.public_origin, validate_plan(_plan())["telemetry"], state)

    asyncio.run(poll())
    return state


def test_telemetry_reads_the_real_operations_page(h) -> None:
    assert _poll(h, "staff").stop_reason == "telemetry_http_403"
    assert _poll(h, "operator").stop_reason == "worker_not_running"
    heartbeat(h.app.state.engine, ping=False)
    running = _poll(h, "operator")
    assert running.stop_reason is None
    assert running.telemetry == [{"cpu_percent": None, "pool_percent": None, "worker_liveness": "running", "queue_age_seconds": 0}]
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Outbox(department_id=h.seed["department_id"], event_key="synthetic-waiting", kind="announcement", payload={},
                        next_attempt_at=m.now() - timedelta(minutes=10)))
    assert _poll(h, "operator").stop_reason == "queue_backlog"


def test_telemetry_with_cpu_and_pool_keeps_its_limits_and_unknown_payloads_are_refused() -> None:
    limits = validate_plan(_plan())["telemetry"]
    assert saturation(telemetry_sample({"cpu_percent": 20, "pool": {"in_use": 3, "capacity": 15}}), limits) is None
    assert saturation(telemetry_sample({"cpu_percent": 85, "pool_percent": 20}), limits) == "cpu_saturation"
    assert saturation(telemetry_sample({"cpu_percent": 20, "pool": {"in_use": 14, "capacity": 15}}), limits) == "db_pool_saturation"
    for payload in ([], {}, {"cpu_percent": 20}, {"metrics": {"metric_version": "department-operations-v1"}}):
        assert telemetry_sample(payload) is None


@pytest.mark.parametrize("age", [0, 3601, True, "300"])
def test_queue_age_limit_is_bounded(age) -> None:
    plan = _plan()
    plan["telemetry"]["queue_age_seconds"] = age
    with pytest.raises(SafetyRefusal):
        validate_plan(plan)
