"""Large audit detail stays complete in storage while list and SIEM readers remain bounded."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from uuid import uuid4

import pytest
from sqlalchemy import event as sqlalchemy_event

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


def test_audit_list_100_rows_has_constant_sql_and_bounded_response(h, monkeypatch):
    """The list projection must not hydrate one subject or one XL payload per row."""
    freeze_clock(monkeypatch, datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc))
    changes = [{"kind": "shifts", "id": f"synthetic-xl-{index}", "revision": index}
               for index in range(4_938)]
    with transaction(h.app.state.engine, write=True) as db:
        for index in range(99):
            db.add(m.AuditEvent(
                department_id=h.seed["department_id"], actor_id=h.seed["identities"]["admin"],
                action="catalogue.create", reason=f"Synthetic bounded row {index}", detail={},
                correlation_id=f"synthetic-bounded-{index}",
            ))
        db.add(m.AuditEvent(
            department_id=h.seed["department_id"], actor_id=h.seed["identities"]["admin"],
            action="bulk.apply", reason="Synthetic bounded XL row",
            detail={"receipt_id": "synthetic-bounded-xl", "input_changes": changes},
            correlation_id="synthetic-bounded-xl-correlation",
        ))

    # Authenticate before timing so login/session bookkeeping is outside the read budget.
    h.client("auditor")
    statements = []
    listener = lambda _connection, _cursor, statement, *_args: statements.append(statement)
    sqlalchemy_event.listen(h.app.state.engine, "before_cursor_execute", listener)
    try:
        response = h.client("auditor").get("/api/audit", params={"limit": 100, "people": "false"})
    finally:
        sqlalchemy_event.remove(h.app.state.engine, "before_cursor_execute", listener)
    assert response.status_code == 200, response.text
    assert len(response.json()["events"]) == 100
    assert len(statements) <= 40, f"audit list grew SQL per row: {len(statements)} statements"
    assert len(response.content) <= 256 * 1024
    xl = next(row for row in response.json()["events"] if row["reason"] == "Synthetic bounded XL row")
    assert xl["detail"]["input_changes_truncated"] is True
    assert len(xl["detail"]["input_changes"]) == audit_log.AUDIT_INPUT_CHANGES_PAGE_LIMIT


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


def test_audit_detail_organisation_group_names_sibling_and_rejects_unknown_ids(h, monkeypatch):
    freeze_clock(monkeypatch, datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc))
    from .governance_support import second_department
    sibling_department_id = second_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        sibling = m.AuditEvent(
            department_id=sibling_department_id, actor_id=h.seed["identities"]["separate-admin"],
            action="auth.config.update", reason="Synthetic sibling organisation setting", detail={},
            correlation_id="synthetic-sibling-organisation-correlation",
        )
        db.add(sibling)
        db.flush()
        sibling_id = sibling.id
    assert h.client("auditor").get(f"/api/audit/{sibling_id}").status_code == 404
    grouped = h.client("auditor").get(f"/api/audit/{sibling_id}?group=organisation")
    assert grouped.status_code == 200, grouped.text
    assert grouped.json()["department"] == "Synthetic separate department"

    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash("Synthetic-Password-123!"))
        foreign = m.AuditEvent(
            department_id=other["department_id"], actor_id=other["identities"][OTHER + "admin"],
            action="auth.config.update", reason="Synthetic cross organisation setting", detail={},
            correlation_id="synthetic-cross-organisation-correlation",
        )
        db.add(foreign)
        db.flush()
        foreign_id = foreign.id
    assert h.client("auditor").get(f"/api/audit/{foreign_id}?group=organisation").status_code == 404
    assert h.client("auditor").get(f"/api/audit/{uuid4()}").status_code == 404
    assert h.client("auditor").get(f"/api/audit/{uuid4()}?group=organisation").status_code == 404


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


def _jsonl_event(h, *, reason, detail, action="bulk.apply"):
    with transaction(h.app.state.engine, write=True) as db:
        event = m.AuditEvent(
            department_id=h.seed["department_id"], actor_id=h.seed["identities"]["admin"],
            action=action, reason=reason, detail=detail, correlation_id=f"corr-{reason}",
        )
        db.add(event)
        db.flush()
        return event.id


def test_audit_jsonl_oversized_empty_changes_always_emits_bounded_line(h, monkeypatch):
    freeze_clock(monkeypatch, datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc))
    event_id = _jsonl_event(h, reason="Synthetic empty changes oversized", detail={
        "receipt_id": "synthetic-empty-receipt", "input_changes": [], "padding": "x" * 90_000,
    })
    response = h.client("auditor").get("/api/audit.jsonl", params={"q": "Synthetic empty changes oversized"})
    assert response.status_code == 200, response.text
    lines = response.content.splitlines()
    assert lines and all(len(line) <= audit_log.AUDIT_SIEM_LINE_MAX_BYTES for line in lines)
    rows = [json.loads(line) for line in lines if json.loads(line)["id"] == event_id]
    assert rows


def test_audit_jsonl_empty_changes_envelope_boundary_sweep(h, monkeypatch):
    freeze_clock(monkeypatch, datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc))
    sizes = list(range(64_890, 64_916)) + [64_904]
    event_ids = []
    with transaction(h.app.state.engine, write=True) as db:
        for size in sizes:
            event = m.AuditEvent(
                department_id=h.seed["department_id"], actor_id=h.seed["identities"]["admin"],
                action="bulk.apply", reason=f"Synthetic SIEM empty boundary {size}",
                detail={"input_changes": [], "other": "x" * size},
                correlation_id=f"corr-siem-empty-boundary-{size}",
            )
            db.add(event)
            db.flush()
            event_ids.append(event.id)
    response = h.client("auditor").get("/api/audit.jsonl", params={"q": "Synthetic SIEM empty boundary"})
    assert response.status_code == 200, response.text
    lines = response.content.splitlines(keepends=True)
    assert all(len(line) <= audit_log.AUDIT_SIEM_LINE_MAX_BYTES for line in lines)
    rows = [json.loads(line) for line in lines]
    assert {row["id"] for row in rows} == set(event_ids)


def test_audit_jsonl_nonempty_changes_boundary_sweep_is_lossless(h, monkeypatch):
    freeze_clock(monkeypatch, datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc))
    cases = [("one", 1, list(range(64_880, 64_921))), ("many", 12, list(range(64_880, 64_921)))]
    expected = {}
    with transaction(h.app.state.engine, write=True) as db:
        for kind, item_count, sizes in cases:
            changes = [
                {"kind": "text", "value": f"synthetic-{index}-" + "y" * 480}
                for index in range(item_count)
            ]
            for size in sizes:
                reason = f"Synthetic SIEM nonempty boundary {kind} {size}"
                event = m.AuditEvent(
                    department_id=h.seed["department_id"], actor_id=h.seed["identities"]["admin"],
                    action="bulk.apply", reason=reason,
                    detail={"input_changes": changes, "other": "x" * size},
                    correlation_id=f"corr-siem-nonempty-boundary-{kind}-{size}",
                )
                db.add(event)
                db.flush()
                expected[event.id] = changes
    response = h.client("auditor").get("/api/audit.jsonl", params={"q": "Synthetic SIEM nonempty boundary"})
    assert response.status_code == 200, response.text
    lines = response.content.splitlines(keepends=True)
    assert all(len(line) <= audit_log.AUDIT_SIEM_LINE_MAX_BYTES for line in lines)
    grouped = {}
    for line in lines:
        row = json.loads(line)
        grouped.setdefault(row["id"], []).append(row)
    assert set(grouped) == set(expected)
    for event_id, rows in grouped.items():
        rows.sort(key=lambda row: row.get("part", 1))
        if "input_changes" in rows[0].get("detail", {}):
            rebuilt = [item for row in rows for item in row["detail"]["input_changes"]]
        else:
            fragments = {}
            for row in rows:
                fragments.setdefault(row["input_changes_item_index"], []).append(
                    row["input_changes_item_fragment"])
            rebuilt = [json.loads("".join(fragments[index])) for index in sorted(fragments)]
        assert rebuilt == expected[event_id]


@pytest.mark.parametrize("value", ["ש" * 20_000 + "🎉" * 10_000, '"' * 35_000], ids=["utf8", "quotes"])
def test_audit_jsonl_large_item_is_lossless_and_byte_bounded(h, monkeypatch, value):
    freeze_clock(monkeypatch, datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc))
    event_id = _jsonl_event(h, reason="Synthetic large item", detail={
        "receipt_id": "synthetic-large-item-receipt", "input_changes": [{"kind": "text", "value": value}],
    })
    response = h.client("auditor").get("/api/audit.jsonl", params={"q": "Synthetic large item"})
    assert response.status_code == 200, response.text
    lines = response.content.splitlines()
    assert lines and all(len(line) <= 65_536 for line in lines)
    rows = [json.loads(line) for line in lines if json.loads(line)["id"] == event_id]
    assert len(rows) > 1
    assert {row["detail"]["receipt_id"] for row in rows} == {"synthetic-large-item-receipt"}
    assert [row["part"] for row in rows] == list(range(1, len(rows) + 1))
    assert {row["parts"] for row in rows} == {len(rows)}
    fragments = sorted(rows, key=lambda row: row["part"])
    rebuilt = "".join(row.get("input_changes_item_fragment", "") for row in fragments)
    assert json.loads(rebuilt) == {"kind": "text", "value": value}


def test_audit_jsonl_10_digit_boundary_stays_chunked_without_degradation(h, monkeypatch):
    freeze_clock(monkeypatch, datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc))
    # This pad leaves just enough room for ten or more chunks and exercises the marker-width repack.
    event_id = _jsonl_event(h, reason="Synthetic ten part boundary", detail={
        "receipt_id": "synthetic-ten-part-receipt", "pad": 65_078,
        "input_changes": [{"kind": "text", "value": "x" * 60_000 + str(index)} for index in range(12)],
    })
    response = h.client("auditor").get("/api/audit.jsonl", params={"q": "Synthetic ten part boundary"})
    assert response.status_code == 200, response.text
    rows = [json.loads(line) for line in response.content.splitlines() if json.loads(line)["id"] == event_id]
    assert len(rows) >= 10
    assert all(len(line) <= 65_536 for line in response.content.splitlines())
    assert {row["parts"] for row in rows} == {len(rows)}
    assert [row["part"] for row in rows] == list(range(1, len(rows) + 1))
    assert all("input_changes_item_fragment" not in row for row in rows)
    assert [item for row in rows for item in row["detail"]["input_changes"]] == [
        {"kind": "text", "value": "x" * 60_000 + str(index)} for index in range(12)]


def test_audit_jsonl_empty_change_kind_uses_unknown_in_page_counts(h, monkeypatch):
    freeze_clock(monkeypatch, datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc))
    changes = [{"kind": "", "id": "synthetic-empty-kind", "revision": 1}] + [
        {"kind": "shifts", "id": f"synthetic-kind-{index}", "revision": index}
        for index in range(audit_log.AUDIT_INPUT_CHANGES_PAGE_LIMIT)]
    with transaction(h.app.state.engine, write=True) as db:
        event = m.AuditEvent(
            department_id=h.seed["department_id"], actor_id=h.seed["identities"]["admin"],
            action="bulk.apply", reason="Synthetic empty input kind", detail={"input_changes": changes},
            correlation_id="synthetic-empty-kind-correlation",
        )
        db.add(event)
        db.flush()
        event_id = event.id
    response = h.client("auditor").get("/api/audit", params={"q": "Synthetic empty input kind", "people": "false"})
    row = next(event for event in response.json()["events"] if event["id"] == event_id)
    assert row["detail"]["input_changes_counts_by_kind"]["unknown"] == 1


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
