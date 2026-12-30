"""API contract and privacy tests for the public status slice."""
import json
from datetime import UTC, datetime

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api import models as m


def test_public_status_is_unauthenticated_and_allowlisted(h):
    with TestClient(h.app, base_url=h.settings.public_origin) as client:
        response = client.get("/api/status")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"status", "observed_at", "components", "notices"}
    assert {row["name"] for row in body["components"]} == {"api", "database", "worker"}
    assert all(set(row) == {"name", "status"} for row in body["components"])
    assert not any(value in json.dumps(body) for value in (h.seed["organisation_id"], h.seed["department_id"]))


def test_status_intake_is_rate_limited_and_redacts_common_identifiers(h, monkeypatch):
    object.__setattr__(h.settings, "public_status_intake_per_hour", 1)
    client = h.client("staff")
    payload = {"kind": "incident", "message": "API failed for test@example.invalid at 192.0.2.10 token=secret-value"}
    first = client.post("/api/status/intake", json=payload)
    assert first.status_code == 201, first.text
    assert client.post("/api/status/intake", json=payload).status_code == 429
    with _transaction(h.app.state.engine) as db:
        row = db.scalar(select(m.StatusIntake))
        assert row is not None
        assert "test@example.invalid" not in row.message
        assert "192.0.2.10" not in row.message
        assert "secret-value" not in row.message


def _transaction(engine):
    from apps.api.db import transaction
    return transaction(engine)


def test_status_notice_management_is_operator_only_and_publicly_projected(h):
    starts = datetime(2026, 10, 3, 6, tzinfo=UTC).isoformat()
    payload = {"kind": "incident", "title": "Synthetic API incident", "summary": "Synthetic requests may fail.",
               "state": "investigating", "starts_at": starts}
    assert h.client("staff").post("/api/status/notices", json=payload).status_code == 403
    created = h.client("operator").post("/api/status/notices", json=payload)
    assert created.status_code == 201, created.text
    row = created.json()
    assert row["revision"] == 1
    public = h.client("staff").get("/api/status")
    assert public.status_code == 200
    notice = next(item for item in public.json()["notices"] if item["id"] == row["id"])
    assert notice["title"] == payload["title"]
    updated = h.client("operator").put(f"/api/status/notices/{row['id']}", json={**payload, "state": "monitoring",
        "expected_revision": 1})
    assert updated.status_code == 200, updated.text
    assert updated.json()["revision"] == 2
    stale = h.client("operator").put(f"/api/status/notices/{row['id']}", json={**payload, "expected_revision": 1})
    assert stale.status_code == 409
    assert h.client("staff").get("/api/status/notices").status_code == 403


def test_status_notice_schema_rejects_mismatched_lifecycle(h):
    starts = datetime(2026, 10, 3, 6, tzinfo=UTC).isoformat()
    response = h.client("operator").post("/api/status/notices", json={
        "kind": "maintenance", "title": "Synthetic", "summary": "Synthetic", "state": "investigating", "starts_at": starts,
    })
    assert response.status_code == 422
