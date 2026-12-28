"""Large audit detail stays complete in storage while list and SIEM readers remain bounded."""
from __future__ import annotations

from datetime import datetime, timezone
import json

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import audit_log
from apps.api.auth import PASSWORDS

from .clock_support import freeze_clock
from .test_organisation_isolation import OTHER, second_organisation


def _large_event(h, monkeypatch):
    freeze_clock(monkeypatch, datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc))
    changes = [
        {"kind": "shifts" if index % 2 else "assignments", "id": f"synthetic-{index:04d}", "revision": index + 1}
        for index in range(4_938)
    ]
    with transaction(h.app.state.engine, write=True) as db:
        event = m.AuditEvent(
            department_id=h.seed["department_id"], actor_id=h.seed["identities"]["admin"],
            action="bulk.apply", reason="Synthetic XL audit reader test",
            detail={"receipt_id": "synthetic-xl-receipt", "input_changes": changes},
            correlation_id="synthetic-xl-correlation",
        )
        db.add(event)
        db.flush()
        return event.id, changes


def test_audit_list_bounds_input_changes_without_mutating_stored_evidence(h, monkeypatch):
    event_id, changes = _large_event(h, monkeypatch)

    response = h.client("auditor").get("/api/audit", params={"q": "Synthetic XL audit reader test", "people": "false"})
    assert response.status_code == 200, response.text
    row = next(event for event in response.json()["events"] if event["id"] == event_id)
    detail = row["detail"]
    assert detail["input_changes"] == changes[:audit_log.AUDIT_INPUT_CHANGES_PAGE_LIMIT]
    assert detail["input_changes_truncated"] is True
    assert detail["input_changes_total"] == len(changes)
    assert detail["input_changes_counts_by_kind"] == {"assignments": 2_469, "shifts": 2_469}

    with transaction(h.app.state.engine) as db:
        stored = db.get(m.AuditEvent, event_id)
        assert stored.detail["input_changes"] == changes


def test_audit_detail_returns_full_input_changes_with_permission_and_isolation(h, monkeypatch):
    event_id, changes = _large_event(h, monkeypatch)

    response = h.client("auditor").get(f"/api/audit/{event_id}")
    assert response.status_code == 200, response.text
    assert response.json()["detail"]["input_changes"] == changes
    assert "input_changes_truncated" not in response.json()["detail"]
    assert h.client("staff").get(f"/api/audit/{event_id}").status_code == 403

    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash("Synthetic-Password-123!"))
        foreign = m.AuditEvent(
            department_id=other["department_id"], actor_id=other["identities"][OTHER + "admin"],
            action="catalogue.create", reason="Synthetic foreign audit event", detail={},
            correlation_id="synthetic-foreign-correlation",
        )
        db.add(foreign)
        db.flush()
        foreign_id = foreign.id
    assert h.client("auditor").get(f"/api/audit/{foreign_id}").status_code == 404


def test_audit_jsonl_chunks_large_input_changes_into_bounded_reconstructable_lines(h, monkeypatch):
    event_id, changes = _large_event(h, monkeypatch)

    response = h.client("auditor").get("/api/audit.jsonl", params={"q": "Synthetic XL audit reader test"})
    assert response.status_code == 200, response.text
    rows = [json.loads(line) for line in response.content.splitlines()]
    parts = [row for row in rows if row["id"] == event_id]
    assert len(parts) > 1
    assert all(len(line) <= audit_log.AUDIT_SIEM_LINE_MAX_BYTES for line in response.content.splitlines())
    assert {row["parts"] for row in parts} == {len(parts)}
    assert [row["part"] for row in parts] == list(range(1, len(parts) + 1))
    rebuilt = [item for row in parts for item in row["detail"]["input_changes"]]
    assert rebuilt == changes


def test_small_siem_event_keeps_existing_single_line_shape(h, monkeypatch):
    freeze_clock(monkeypatch, datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc))
    with transaction(h.app.state.engine, write=True) as db:
        event = m.AuditEvent(
            department_id=h.seed["department_id"], actor_id=h.seed["identities"]["admin"],
            action="catalogue.create", reason="Synthetic small audit reader test", detail={},
            correlation_id="synthetic-small-correlation",
        )
        db.add(event)
        db.flush()
        event_id = event.id
    response = h.client("auditor").get("/api/audit.jsonl", params={"q": "Synthetic small audit reader test"})
    rows = [json.loads(line) for line in response.content.splitlines()]
    row = next(item for item in rows if item["id"] == event_id)
    assert set(row) == {
        "schema_version", "id", "occurred_at", "department_id", "actor_id", "actor_display_name",
        "action", "kind", "target_id", "summary", "reason", "self_approved", "correlation_id", "detail",
    }
