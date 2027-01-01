"""Track 3: SIEM incremental audit JSONL export, scoped agent call log, and operator auth summary."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
import hashlib
import json
import subprocess
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.api import main, models as m
from apps.api.auth import PASSWORDS
from apps.api.db import bind_organisation, transaction
from apps.api.errors import Problem
from apps.api.services import audit_log
from apps.api.services.signed_cursor import SignedCursor
from apps.api.settings import Settings
from packages.contracts import schemas as s

from .api_command_cases import DATA_KEY_ATTR
from .clock_support import freeze_clock
from .conftest import TEST_PASSWORD
from .governance_support import identity, second_department
from .test_client_agent_access import AGENT_DOM
from .test_organisation_isolation import OTHER, second_organisation


def _parse_ndjson(raw: bytes) -> list[dict]:
    text = raw.decode("utf-8")
    if not text:
        return []
    lines = text.splitlines()
    return [json.loads(line) for line in lines]


def _seed_agent_call(
    engine,
    *,
    organisation_id: str,
    department_id: str,
    identity_id: str,
    person_id: str,
    client_id: str = "https://agent.example.test/client",
    client_name: str = "Synthetic Helper",
    tool: str = "list_my_duties",
    outcome: str = "OK",
    correlation_id: str | None = None,
    elapsed_ms: int | None = None,
    created_at: datetime | None = None,
) -> tuple[str, str]:
    with transaction(engine, write=True) as db:
        if db.get(m.AgentClient, client_id) is None:
            db.add(m.AgentClient(id=client_id, name=client_name, redirect_uris=["http://127.0.0.1:32180/cb"]))
            db.flush()
        grant = db.scalar(
            select(m.AgentGrant).where(
                m.AgentGrant.organisation_id == organisation_id,
                m.AgentGrant.department_id == department_id,
                m.AgentGrant.person_id == person_id,
                m.AgentGrant.client_id == client_id,
                m.AgentGrant.revoked_at.is_(None),
            )
        )
        if grant is None:
            moment = m.now()
            grant = m.AgentGrant(
                organisation_id=organisation_id,
                department_id=department_id,
                identity_id=identity_id,
                person_id=person_id,
                client_id=client_id,
                resource="https://app.example.test/mcp",
                scopes=["employee.read"],
                last_refresh_at=moment,
                last_used_at=moment,
            )
            db.add(grant)
            db.flush()
        call = m.AgentCall(
            organisation_id=organisation_id,
            grant_id=grant.id,
            client_id=client_id,
            tool=tool,
            outcome=outcome,
            correlation_id=correlation_id or f"corr-{uuid4().hex[:12]}",
            transport_status=200 if elapsed_ms is not None else None,
            downstream_status=200 if elapsed_ms is not None and outcome == "OK" else None,
            elapsed_ms=elapsed_ms,
            error_code=outcome if elapsed_ms is not None and outcome != "OK" else None,
            created_at=created_at or m.now(),
        )
        db.add(call)
        db.flush()
        return grant.id, call.id


# ---------------------------------------------------------------------------
# 1. GET /api/audit.jsonl — NDJSON export with opaque cursor
# ---------------------------------------------------------------------------


def test_audit_jsonl_structure_headers_and_opaque_cursor_polling(h):
    # Generate two known audited changes.
    h.command("admin", "catalogue.create", {"catalogue": "people", "value": {"display_name": "Fictional Export One"}, "reason": "Export test one"})
    h.command("admin", "catalogue.create", {"catalogue": "people", "value": {"display_name": "Fictional Export Two"}, "reason": "Export test two"})

    # Initial export uses chronological order and returns an opaque cursor header (never raw seq).
    resp = h.client("auditor").get("/api/audit.jsonl")
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("application/x-ndjson")
    assert resp.headers["content-disposition"].startswith('attachment; filename="')
    assert resp.headers["content-disposition"].endswith('.jsonl"')
    rows = _parse_ndjson(resp.content)
    assert len(rows) >= 2
    assert resp.headers["x-audit-count"] == str(len(rows))
    assert resp.headers["x-export-sha256"] == hashlib.sha256(resp.content).hexdigest()
    assert "x-audit-last-seq" not in resp.headers
    assert "x-export-truncated" not in resp.headers
    cursor = resp.headers["x-audit-next-cursor"]
    assert cursor
    assert resp.headers["x-audit-cursor-overlap-seconds"] == str(audit_log.AUDIT_CURSOR_OVERLAP_SECONDS)

    # OpenAPI schema exposes cursor and no longer exposes since_seq.
    params = h.app.openapi()["paths"]["/api/audit.jsonl"]["get"]["parameters"]
    param_names = {p["name"] for p in params}
    assert "cursor" in param_names
    assert "since_seq" not in param_names

    expected_keys = {
        "schema_version", "id", "occurred_at", "department_id",
        "actor_id", "actor_display_name", "action", "kind", "target_id",
        "summary", "reason", "self_approved", "correlation_id", "detail",
    }
    ordered_keys = []
    for row in rows:
        assert set(row.keys()) == expected_keys
        assert "seq" not in row
        assert row["schema_version"] == "1"
        assert isinstance(row["self_approved"], bool)
        assert row["department_id"] == h.seed["department_id"]
        parsed_dt = datetime.fromisoformat(row["occurred_at"])
        assert parsed_dt.utcoffset() == timedelta(0)
        ordered_keys.append((parsed_dt, row["id"]))
    assert ordered_keys == sorted(ordered_keys)

    # Create two new events and poll incrementally using X-Audit-Next-Cursor.
    seen_ids = {row["id"] for row in rows}
    h.command("admin", "catalogue.create", {"catalogue": "people", "value": {"display_name": "Fictional Export Three"}, "reason": "Export test three"})
    h.command("admin", "catalogue.create", {"catalogue": "people", "value": {"display_name": "Fictional Export Four"}, "reason": "Export test four"})
    delta_resp = h.client("auditor").get("/api/audit.jsonl", params={"cursor": cursor})
    assert delta_resp.status_code == 200, delta_resp.text
    assert "x-audit-last-seq" not in delta_resp.headers
    assert delta_resp.headers["x-audit-next-cursor"]
    assert delta_resp.headers["x-export-sha256"] == hashlib.sha256(delta_resp.content).hexdigest()
    delta_rows = _parse_ndjson(delta_resp.content)
    new_rows = [row for row in delta_rows if row["id"] not in seen_ids]
    new_reasons = [row["reason"] for row in new_rows]
    assert "Export test three" in new_reasons and "Export test four" in new_reasons
    assert all("seq" not in row for row in delta_rows)

    # Passing legacy since_seq query param has no filtering effect.
    ignored = h.client("auditor").get("/api/audit.jsonl?since_seq=999999999")
    assert ignored.status_code == 200
    assert len(_parse_ndjson(ignored.content)) >= len(rows) + 2


@pytest.mark.parametrize("backend", ["h", pytest.param("pg", marks=pytest.mark.postgres)], ids=["sqlite", "postgres"])
def test_audit_jsonl_cursor_catches_out_of_order_concurrent_commits(request, backend):
    h = request.getfixturevalue(backend)
    engine = h.app.state.engine
    dept_id = h.seed["department_id"]
    org_id = h.seed["organisation_id"]
    actor_id = h.seed["identities"]["admin"]
    t0 = m.now()
    e1_id = m.uid()
    e2_id = m.uid()

    def make_event(event_id: str, created_at: datetime, reason: str) -> m.AuditEvent:
        return m.AuditEvent(
            id=event_id,
            department_id=dept_id,
            actor_id=actor_id,
            action="catalogue.create",
            target_id=None,
            reason=reason,
            detail={},
            correlation_id=f"corr-{event_id[:8]}",
            created_at=created_at,
        )

    if engine.dialect.name == "postgresql":
        # Real two-transaction concurrent MVCC ordering: T1 inserts E1 at t0 and stays open while
        # T2 commits E2 at t0+1s and Poll 1 runs; T1 commits E1 before Poll 2.
        s1 = Session(engine)
        s2 = Session(engine)
        try:
            bind_organisation(s1, org_id)
            s1.add(make_event(e1_id, t0, "Concurrent commit earlier timestamp"))
            s1.flush()

            bind_organisation(s2, org_id)
            s2.add(make_event(e2_id, t0 + timedelta(seconds=1), "Concurrent commit later timestamp"))
            s2.commit()

            poll1 = h.client("auditor").get("/api/audit.jsonl")
            assert poll1.status_code == 200, poll1.text
            poll1_rows = _parse_ndjson(poll1.content)
            poll1_ids = {row["id"] for row in poll1_rows}
            assert e2_id in poll1_ids
            assert e1_id not in poll1_ids
            cursor1 = poll1.headers["x-audit-next-cursor"]

            s1.commit()
        finally:
            s1.close()
            s2.close()
    else:
        # SQLite serializes writers: commit E2 (t0+1s), poll, then commit late-arriving E1 (t0).
        with transaction(engine, write=True) as db:
            db.add(make_event(e2_id, t0 + timedelta(seconds=1), "Out-of-order later timestamp"))
        poll1 = h.client("auditor").get("/api/audit.jsonl")
        assert poll1.status_code == 200, poll1.text
        poll1_rows = _parse_ndjson(poll1.content)
        poll1_ids = {row["id"] for row in poll1_rows}
        assert e2_id in poll1_ids
        assert e1_id not in poll1_ids
        cursor1 = poll1.headers["x-audit-next-cursor"]

        with transaction(engine, write=True) as db:
            db.add(make_event(e1_id, t0, "Out-of-order earlier timestamp"))

    poll2 = h.client("auditor").get("/api/audit.jsonl", params={"cursor": cursor1})
    assert poll2.status_code == 200, poll2.text
    poll2_rows = _parse_ndjson(poll2.content)
    poll2_ids = {row["id"] for row in poll2_rows}
    assert e1_id in poll2_ids

    deduped = {row["id"]: row for row in [*poll1_rows, *poll2_rows]}
    assert e1_id in deduped and e2_id in deduped


def test_audit_jsonl_truncated_burst_drains_completely_without_loop(h, monkeypatch):
    engine = h.app.state.engine
    dept_id = h.seed["department_id"]
    actor_id = h.seed["identities"]["admin"]
    # Include both distinct timestamps and equal-timestamp ties across multiple pages.
    base = m.now() - timedelta(minutes=5)
    inserted_ids = []
    with transaction(engine, write=True) as db:
        for i, offset in enumerate((0, 0, 0, 1, 2, 2, 3)):
            eid = m.uid()
            inserted_ids.append(eid)
            db.add(m.AuditEvent(
                id=eid,
                department_id=dept_id,
                actor_id=actor_id,
                action="catalogue.create",
                target_id=None,
                reason=f"Burst event {i}",
                detail={},
                correlation_id=f"corr-burst-{i}",
                created_at=base + timedelta(seconds=offset),
            ))

    monkeypatch.setattr(main, "AUDIT_EXPORT_MAX", 2)
    collected: dict[str, dict] = {}
    cursor = None
    pages = 0
    while True:
        pages += 1
        assert pages <= 20, "Truncated burst pagination failed to terminate"
        params = {"cursor": cursor} if cursor is not None else {}
        resp = h.client("auditor").get("/api/audit.jsonl", params=params)
        assert resp.status_code == 200, resp.text
        rows = _parse_ndjson(resp.content)
        assert len(rows) <= 2
        assert resp.headers["x-export-sha256"] == hashlib.sha256(resp.content).hexdigest()
        for row in rows:
            assert "seq" not in row
            assert row["id"] not in collected, "Drain pages must progress strictly without repeating rows"
            collected[row["id"]] = row
        cursor = resp.headers["x-audit-next-cursor"]
        if "x-export-truncated" not in resp.headers:
            break
        assert resp.headers["x-export-truncated"] == "2"

    assert pages >= 4
    assert set(inserted_ids) <= set(collected.keys())

    # After draining, a follow-up tail poll returns newly committed events cleanly.
    follow_id = m.uid()
    with transaction(engine, write=True) as db:
        db.add(m.AuditEvent(
            id=follow_id,
            department_id=dept_id,
            actor_id=actor_id,
            action="catalogue.create",
            target_id=None,
            reason="Post-drain event",
            detail={},
            correlation_id="corr-post-drain",
            created_at=m.now(),
        ))
    follow_collected = {}
    follow_pages = 0
    while True:
        follow_pages += 1
        assert follow_pages <= 20
        resp = h.client("auditor").get("/api/audit.jsonl", params={"cursor": cursor})
        assert resp.status_code == 200, resp.text
        for row in _parse_ndjson(resp.content):
            follow_collected[row["id"]] = row
        cursor = resp.headers["x-audit-next-cursor"]
        if "x-export-truncated" not in resp.headers:
            break
    assert follow_id in follow_collected


def test_audit_jsonl_cursor_rejects_cross_department_cross_org_and_malformed(h):
    # Obtain a valid cursor in the primary department.
    resp = h.client("auditor").get("/api/audit.jsonl")
    assert resp.status_code == 200
    valid_cursor = resp.headers["x-audit-next-cursor"]

    # Cursor from another department in the same organisation -> 422.
    other_dept_id = second_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(
            department_id=other_dept_id,
            identity_id=h.seed["identities"]["separate-admin"],
            role="auditor",
            starts_on=date(2020, 1, 1),
        ))
    other_dept_resp = h.client("separate-admin").get("/api/audit.jsonl")
    assert other_dept_resp.status_code == 200
    other_dept_cursor = other_dept_resp.headers["x-audit-next-cursor"]
    assert h.client("auditor").get("/api/audit.jsonl", params={"cursor": other_dept_cursor}).status_code == 422
    assert h.client("separate-admin").get("/api/audit.jsonl", params={"cursor": valid_cursor}).status_code == 422

    # Cursor from another organisation -> 422.
    with transaction(h.app.state.engine, write=True) as db:
        other_org = second_organisation(db, PASSWORDS.hash("Synthetic-Password-123!"))
    other_org_cursor = audit_log.encode_export_cursor(
        audit_log.AuditExportCursor(mode="tail", since_ts=m.now()),
        other_org["organisation_id"],
        other_org["department_id"],
        h.settings,
    )
    assert h.client("auditor").get("/api/audit.jsonl", params={"cursor": other_org_cursor}).status_code == 422

    # Tampered, truncated, empty, wrong-purpose, and malformed cursors -> 422.
    parts = valid_cursor.split(".")
    assert len(parts) == 3
    flipped_payload = ("A" if parts[1][0] != "A" else "B") + parts[1][1:]
    flipped_sig = ("A" if parts[2][0] != "A" else "B") + parts[2][1:]
    folded_cursor = audit_log._token([m.now().isoformat(), m.uid()])
    for bad in (
        "",
        "not-a-cursor",
        "v2." + parts[1] + "." + parts[2],
        parts[0] + "." + flipped_payload + "." + parts[2],
        parts[0] + "." + parts[1] + "." + flipped_sig,
        valid_cursor[:-4],
        valid_cursor + "extra",
        folded_cursor,
        "v1..invalid",
    ):
        bad_resp = h.client("auditor").get("/api/audit.jsonl", params={"cursor": bad})
        assert bad_resp.status_code == 422, f"Expected 422 for cursor {bad!r}, got {bad_resp.status_code}"

    # Combining cursor with custom sort -> 422.
    sorted_resp = h.client("auditor").get("/api/audit.jsonl", params={
        "cursor": valid_cursor, "filter": json.dumps({"sort": ["person", "asc"]}),
    })
    assert sorted_resp.status_code == 422


def test_audit_jsonl_truncation_header_and_rbac_and_rate_limit(h, monkeypatch):
    # RBAC: unauthenticated -> 401
    with TestClient(h.app, base_url=h.settings.public_origin) as anon:
        assert anon.get("/api/audit.jsonl").status_code == 401

    # RBAC: non-audit roles -> 403; audit.read roles -> 200
    for role in ("staff", "coordinator", "approver", "credentialer"):
        assert h.client(role).get("/api/audit.jsonl").status_code == 403
    for role in ("admin", "auditor", "operator"):
        assert h.client(role).get("/api/audit.jsonl").status_code == 200

    # Truncation header when capped at AUDIT_EXPORT_MAX
    for i in range(4):
        h.command("admin", "catalogue.create", {"catalogue": "people", "value": {"display_name": f"Fictional Cap {i}"}, "reason": f"Cap {i}"})
    monkeypatch.setattr(main, "AUDIT_EXPORT_MAX", 2)
    capped = h.client("auditor").get("/api/audit.jsonl")
    assert capped.status_code == 200
    capped_rows = _parse_ndjson(capped.content)
    assert len(capped_rows) == 2
    assert capped.headers["x-audit-count"] == "2"
    assert capped.headers["x-export-truncated"] == "2"
    assert capped.headers["x-audit-next-cursor"]
    assert "x-audit-last-seq" not in capped.headers
    assert capped.headers["x-export-sha256"] == hashlib.sha256(capped.content).hexdigest()

    # Export rate limit applies to /api/audit.jsonl
    previous_rate = h.settings.rate_exports_per_minute
    object.__setattr__(h.settings, "rate_exports_per_minute", 1)
    try:
        freeze_clock(monkeypatch)  # Both requests count in one minute, also when a new one is about to begin.
        # Use a fresh identity with auditor role so previous requests don't consume its bucket.
        identity(h, "siem_limited", ["auditor"])
        client = h.client("siem_limited")
        assert client.get("/api/audit.jsonl").status_code == 200
        assert client.get("/api/audit.jsonl").status_code == 429
    finally:
        object.__setattr__(h.settings, "rate_exports_per_minute", previous_rate)


def test_audit_jsonl_matches_audit_privacy_withdrawal_and_balance_masking(h):
    from .test_leave_types import request_leave

    # 1. Rule privacy scope: operator (no rules.read) sees neither rule events nor others' sign-ins.
    h.policy({"kind": "max_hours", "hours": 40, "window_days": 7}, {"person_id": h.seed["people"][0]})
    op_api_ids = {row["id"] for row in h.get("operator", "/api/audit?people=false")["events"]}
    op_jsonl_rows = _parse_ndjson(h.client("operator").get("/api/audit.jsonl").content)
    op_jsonl_ids = {row["id"] for row in op_jsonl_rows}
    assert op_jsonl_ids == op_api_ids
    assert not any(row["action"].startswith(("policy.", "rule.", "exception.")) for row in op_jsonl_rows)

    # 2. Withdrawal reason masking parity: private withdrawal reason is masked for non-authors.
    leave_rec = request_leave(h, role="staff")["record"]
    secret_reason = "Private medical withdrawal reason synthetic-991"
    h.command("staff", "request.decide", {"decision": "withdraw", "reason": secret_reason},
              target=leave_rec["id"], revision=leave_rec["revision"])
    api_events = h.get("auditor", f"/api/audit?people=false&target_id={leave_rec['id']}")["events"]
    jsonl_events = _parse_ndjson(h.client("auditor").get(f"/api/audit.jsonl?target_id={leave_rec['id']}").content)
    assert len(jsonl_events) == len(api_events)
    assert secret_reason not in json.dumps(jsonl_events)
    assert {e["id"]: e["reason"] for e in jsonl_events} == {e["id"]: e["reason"] for e in api_events}

    # 3. Balance detail masking parity: operator cannot read leave_balance_overdrawn/balance_confirmation.
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.AuditEvent(
            department_id=h.seed["department_id"],
            actor_id=h.seed["identities"]["approver"],
            action="request.decide",
            target_id=leave_rec["id"],
            reason="Approved leave",
            detail={"leave_balance_overdrawn": True, "payload_fields": ["decision", "balance_confirmation"]},
            correlation_id="corr-balance-mask-test",
        ))
    op_balance_api = h.get("operator", f"/api/audit?people=false&target_id={leave_rec['id']}")["events"]
    op_balance_jsonl = _parse_ndjson(h.client("operator").get(f"/api/audit.jsonl?target_id={leave_rec['id']}").content)
    assert {e["id"]: e["detail"] for e in op_balance_jsonl} == {e["id"]: e["detail"] for e in op_balance_api}
    for row in op_balance_jsonl:
        assert "leave_balance_overdrawn" not in row["detail"]
        assert "balance_confirmation" not in (row["detail"].get("payload_fields") or [])


def test_audit_jsonl_multi_tenant_isolation(h):
    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash("Synthetic-Password-123!"))
        db.add(m.AuditEvent(
            department_id=other["department_id"],
            actor_id=other["identities"][OTHER + "admin"],
            action="catalogue.create",
            target_id=None,
            reason="FOREIGN-ORG-SECRET-AUDIT-777",
            detail={},
            correlation_id="corr-foreign-audit",
        ))
    resp = h.client("auditor").get("/api/audit.jsonl")
    assert resp.status_code == 200
    assert "FOREIGN-ORG-SECRET-AUDIT-777" not in resp.text
    rows = _parse_ndjson(resp.content)
    assert all(row["department_id"] == h.seed["department_id"] for row in rows)


# ---------------------------------------------------------------------------
# 2. GET /api/agent-calls — Tenant/department scoped agent call metadata
# ---------------------------------------------------------------------------


def test_agent_calls_scoping_filtering_pagination_and_rbac(h):
    engine = h.app.state.engine
    dept_id = h.seed["department_id"]
    org_id = h.seed["organisation_id"]
    staff_id = h.seed["identities"]["staff"]
    person_id = h.seed["people"][0]

    # Seed calls in current department with different tools, outcomes, and timestamps.
    t1 = datetime(2026, 10, 10, 9, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 10, 11, 10, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 10, 12, 11, 0, tzinfo=timezone.utc)
    grant_a, call_1 = _seed_agent_call(
        engine, organisation_id=org_id, department_id=dept_id, identity_id=staff_id, person_id=person_id,
        tool="list_my_duties", outcome="OK", correlation_id="corr-call-1", created_at=t1,
    )
    _, call_2 = _seed_agent_call(
        engine, organisation_id=org_id, department_id=dept_id, identity_id=staff_id, person_id=person_id,
        tool="list_colleagues", outcome="INVALID_PARAMS", correlation_id="corr-call-2", elapsed_ms=0, created_at=t2,
    )
    grant_b, call_3 = _seed_agent_call(
        engine, organisation_id=org_id, department_id=dept_id, identity_id=staff_id, person_id=person_id,
        client_id="https://second.example.test/bot", client_name="Second Bot",
        tool="list_my_duties", outcome="OK", correlation_id="corr-call-3", elapsed_ms=35, created_at=t3,
    )

    # Seed a call in a second organisation AND a call in a sibling department of the same org.
    sibling_dept_id = second_department(h)
    with transaction(engine, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))

    foreign_grant, _ = _seed_agent_call(
        engine, organisation_id=other["organisation_id"], department_id=other["department_id"],
        identity_id=other["identities"][OTHER + "staff"], person_id=other["people"][0],
        tool="list_my_duties", outcome="OK", correlation_id="corr-foreign-org-secret", elapsed_ms=901, created_at=t3,
    )
    sibling_grant, _ = _seed_agent_call(
        engine, organisation_id=org_id, department_id=sibling_dept_id,
        identity_id=staff_id, person_id=person_id,
        tool="list_my_duties", outcome="OK", correlation_id="corr-sibling-dept-secret", elapsed_ms=902, created_at=t3,
    )

    # RBAC: unauthenticated -> 401
    with TestClient(h.app, base_url=h.settings.public_origin) as anon:
        assert anon.get("/api/agent-calls").status_code == 401

    # RBAC: admin, auditor, operator allowed; others refused
    for role in ("staff", "coordinator", "approver", "credentialer"):
        assert h.client(role).get("/api/agent-calls").status_code == 403
    for role in ("admin", "auditor", "operator"):
        data = h.get(role, "/api/agent-calls")
        assert data["total"] == 3
        assert len(data["calls"]) == 3
        assert [c["id"] for c in data["calls"]] == [call_3, call_2, call_1]
        assert [(c["transport_status"], c["downstream_status"], c["elapsed_ms"], c["error_code"])
                for c in data["calls"]] == [(200, 200, 35, None), (200, None, 0, "INVALID_PARAMS"),
                                           (None, None, None, None)]
        assert data["has_more"] is False

    # Metadata-only contract & strict tenant/department isolation
    body = h.get("auditor", "/api/agent-calls")
    raw = json.dumps(body)
    assert "corr-foreign-org-secret" not in raw
    assert "corr-sibling-dept-secret" not in raw
    for row in body["calls"]:
        assert set(row.keys()) == {
            "id", "created_at", "grant_id", "client_id", "client_name", "client_host",
            "tool", "outcome", "correlation_id", "identity_display_name",
            "transport_status", "downstream_status", "elapsed_ms", "error_code",
        }
        assert "token" not in raw.lower()
        assert "secret" not in raw.lower()

    # Explicitly probing foreign or sibling grant_id returns 0 calls.
    assert h.get("auditor", f"/api/agent-calls?grant_id={foreign_grant}")["calls"] == []
    assert h.get("auditor", f"/api/agent-calls?grant_id={sibling_grant}")["calls"] == []

    # Filters: grant_id, tool, outcome, from/to
    by_grant = h.get("admin", f"/api/agent-calls?grant_id={grant_b}")
    assert [c["id"] for c in by_grant["calls"]] == [call_3]
    assert by_grant["calls"][0]["client_name"] == "Second Bot"
    assert by_grant["calls"][0]["client_host"] == "second.example.test"

    by_tool = h.get("admin", "/api/agent-calls?tool=list_colleagues")
    assert [c["id"] for c in by_tool["calls"]] == [call_2]

    by_outcome = h.get("admin", "/api/agent-calls?outcome=INVALID_PARAMS")
    assert [c["id"] for c in by_outcome["calls"]] == [call_2]

    by_date = h.get("admin", "/api/agent-calls?from=2026-10-11&to=2026-10-11")
    assert [c["id"] for c in by_date["calls"]] == [call_2]

    # Pagination
    page1 = h.get("admin", "/api/agent-calls?offset=0&limit=2")
    assert [c["id"] for c in page1["calls"]] == [call_3, call_2]
    assert page1["total"] == 3 and page1["has_more"] is True
    assert [row["elapsed_ms"] for row in page1["calls"]] == [35, 0]
    continuation = h.get("auditor", "/api/agent-calls?limit=1&cursor=" + h.get(
        "admin", "/api/agent-calls?limit=1")["next_cursor"])
    assert continuation["calls"] == [page1["calls"][1]]

    page2 = h.get("admin", "/api/agent-calls?offset=2&limit=2")
    assert [c["id"] for c in page2["calls"]] == [call_1]
    assert page2["total"] == 3 and page2["has_more"] is False

    # A real continuation cannot be replayed by a reader of either neighbouring scope.
    cursor = page1["next_cursor"]
    assert cursor and page2["next_cursor"] is None
    for reader, grant in (("separate-admin", sibling_grant), (OTHER + "admin", foreign_grant)):
        assert [c["grant_id"] for c in h.get(reader, "/api/agent-calls")["calls"]] == [grant]
        refused = h.get(reader, f"/api/agent-calls?cursor={cursor}", status=422)
        assert refused["error"]["code"] == "INVALID_CURSOR"
    for role in ("staff", "coordinator", "approver", "credentialer"):
        h.get(role, f"/api/agent-calls?cursor={cursor}", status=403)
    for role in ("admin", "operator", "auditor"):
        assert h.get(role, f"/api/agent-calls?limit=2&cursor={cursor}")["calls"] == page2["calls"]

    for query in ("limit=0", "limit=101", "offset=-1", "offset=1000001", "cursor=" + "x" * 1001):
        h.get("admin", f"/api/agent-calls?{query}", status=422)


def test_signed_cursor_requires_a_key_and_binds_purpose_and_organisation():
    settings = Settings(environment="production")
    actor = SimpleNamespace(organisation_id=m.uid(), department_id=m.uid())

    def positions(purpose=b"test-list:v1"):
        return SignedCursor(settings, actor, purpose=purpose, filters={})

    with pytest.raises(Problem) as unavailable:
        positions()
    assert unavailable.value.status == 503
    settings = replace(settings, **{DATA_KEY_ATTR: "ab" * 32})
    position = (datetime(2026, 10, 12, 12, tzinfo=UTC), m.uid())
    token = positions().encode(*position)
    assert positions().decode(token) == position
    wrong_purpose = positions(b"another-list:v1")
    actor.organisation_id = m.uid()
    for reader in (wrong_purpose, positions()):
        with pytest.raises(Problem) as invalid:
            reader.decode(token)
        assert invalid.value.code == "INVALID_CURSOR"


def test_agent_calls_cursor_preserves_ties_and_rejects_changed_scope(h):
    client = h.client("admin")
    instant = datetime(2026, 10, 12, 11, 0, 0, 123456, tzinfo=UTC)

    def record(at):
        return _seed_agent_call(
            h.app.state.engine, organisation_id=h.seed["organisation_id"], department_id=h.seed["department_id"],
            identity_id=h.seed["identities"]["staff"], person_id=h.seed["people"][0], created_at=at,
        )

    tied = sorted((record(instant)[1] for _ in range(4)), reverse=True)
    grant, oldest = record(instant - timedelta(microseconds=1))
    filters = {"grant_id": grant, "tool": "list_my_duties", "outcome": "OK", "from": "2026-10-10", "to": "2026-10-13"}
    first = client.get("/api/agent-calls", params={**filters, "limit": 2}).json()
    assert [c["id"] for c in first["calls"]] == tied[:2]
    cursor = first["next_cursor"]
    record(instant + timedelta(seconds=1))
    second = client.get("/api/agent-calls", params={**filters, "tool": " list_my_duties ", "cursor": cursor,
                                                     "limit": 2}).json()
    assert [c["id"] for c in second["calls"]] == tied[2:]
    assert second["total"] == 6 and second["has_more"]
    last = client.get("/api/agent-calls", params={**filters, "cursor": second["next_cursor"]}).json()
    assert [c["id"] for c in last["calls"]] == [oldest]
    assert not last["has_more"] and last["next_cursor"] is None

    version, position, signature = cursor.split(".")
    changed_signature = ("a" if signature[0] != "a" else "b") + signature[1:]
    for bad in ("", "broken", cursor[:-1], cursor + "=", f"v2.{position}.{signature}",
                f"{version}.{position}.{changed_signature}",
                f"{version}.x{position}.{signature}", f"{version}.{position}.é", f"{version}.é.{signature}"):
        response = client.get("/api/agent-calls", params={**filters, "cursor": bad})
        assert response.status_code == 422 and response.json()["error"]["code"] == "INVALID_CURSOR"
    for key in filters:
        changed = {k: v for k, v in filters.items() if k != key}
        response = client.get("/api/agent-calls", params={**changed, "cursor": cursor})
        assert response.status_code == 422 and response.json()["error"]["code"] == "INVALID_CURSOR"
    assert client.get("/api/agent-calls", params={**filters, "cursor": cursor, "offset": 1}).status_code == 422


# ---------------------------------------------------------------------------
# 3. GET /api/system/auth-summary — Strictly operator-only aggregated counts
# ---------------------------------------------------------------------------


def test_system_auth_summary_operator_only_and_zero_pii_aggregates(h):
    now = m.now()
    secret_account_hash = "a1b2c3d4" * 8
    secret_peer_hash = "e5f60718" * 8
    secret_corr = "corr-login-secret-999"
    secret_session = str(uuid4())

    with transaction(h.app.state.engine, write=True) as db:
        db.add_all([
            # Within last 24h (counted in 24h and 7d)
            m.AuthLoginEvent(
                account_hash=secret_account_hash, peer_hash=secret_peer_hash, outcome="success",
                correlation_id=secret_corr, session_id=secret_session, created_at=now - timedelta(hours=2),
            ),
            m.AuthLoginEvent(
                account_hash=secret_account_hash, peer_hash=secret_peer_hash, outcome="INVALID_LOGIN",
                correlation_id="corr-login-fail-1", created_at=now - timedelta(hours=3),
            ),
            m.AuthLoginEvent(
                account_hash=secret_account_hash, peer_hash=secret_peer_hash, outcome="LOGIN_RATE_LIMIT",
                correlation_id="corr-login-rl-1", created_at=now - timedelta(hours=4),
            ),
            # 3 days ago (counted in 7d only, not 24h)
            m.AuthLoginEvent(
                account_hash=secret_account_hash, peer_hash=secret_peer_hash, outcome="success",
                correlation_id="corr-login-3d", created_at=now - timedelta(days=3),
            ),
            m.AuthLoginEvent(
                account_hash=secret_account_hash, peer_hash=secret_peer_hash, outcome="INVALID_LOGIN",
                correlation_id="corr-login-3d-fail", created_at=now - timedelta(days=3),
            ),
            # 10 days ago (excluded from both 24h and 7d)
            m.AuthLoginEvent(
                account_hash=secret_account_hash, peer_hash=secret_peer_hash, outcome="OLD_OUTCOME",
                correlation_id="corr-login-10d", created_at=now - timedelta(days=10),
            ),
        ])

    # Unauthenticated -> 401
    with TestClient(h.app, base_url=h.settings.public_origin) as anon:
        assert anon.get("/api/system/auth-summary").status_code == 401

    # Strict operator-only: every other role (including admin and auditor!) MUST be refused with 403.
    for role in ("admin", "auditor", "coordinator", "approver", "credentialer", "staff"):
        assert h.client(role).get("/api/system/auth-summary").status_code == 403

    # Operator gets strictly aggregated counts.
    data = h.get("operator", "/api/system/auth-summary")
    assert set(data.keys()) == {
        "observed_at", "last_24h_total", "last_24h_outcomes",
        "last_7d_total", "last_7d_outcomes", "daily",
    }
    assert data["last_24h_outcomes"]["success"] >= 1
    assert data["last_24h_outcomes"]["INVALID_LOGIN"] == 1
    assert data["last_24h_outcomes"]["LOGIN_RATE_LIMIT"] == 1
    assert data["last_24h_total"] == sum(data["last_24h_outcomes"].values())

    assert data["last_7d_outcomes"]["success"] >= data["last_24h_outcomes"]["success"] + 1
    assert data["last_7d_outcomes"]["INVALID_LOGIN"] == 2
    assert data["last_7d_outcomes"]["LOGIN_RATE_LIMIT"] == 1
    assert "OLD_OUTCOME" not in data["last_7d_outcomes"]
    assert data["last_7d_total"] == sum(data["last_7d_outcomes"].values())
    assert sum(bucket["total"] for bucket in data["daily"]) == data["last_7d_total"]

    # Zero PII / hashes / correlation IDs / session IDs anywhere in the response!
    serialised = json.dumps(data)
    for forbidden in (
        "account_hash", "peer_hash", "session_id", "correlation_id",
        secret_account_hash, secret_peer_hash, secret_corr, secret_session,
    ):
        assert forbidden not in serialised


# ---------------------------------------------------------------------------
# 4. Compiled-client UI unit test for Recent agent calls section
# ---------------------------------------------------------------------------


def test_client_recent_agent_calls_section_renders_and_handles_errors(client_modules):
    mod_url = json.dumps((client_modules / "agent_access.js").as_uri())
    api_url = json.dumps((client_modules / "api.js").as_uri())
    script = AGENT_DOM + f"""
globalThis.CSS = {{escape: s => String(s)}};
globalThis.matchMedia = () => ({{matches: false, addEventListener() {{}}, removeEventListener() {{}}}});
const copied = [];
Object.defineProperty(globalThis, 'navigator', {{
  value: {{clipboard: {{writeText: async v => {{ copied.push(v); }}}}}},
  configurable: true,
}});
const mod = await import({mod_url});
const {{ApiError, clearSessionState}} = await import({api_url});

// 1. Loaded state with calls + copyable correlation_id.
const host = mod.recentAgentCallsSection({{
  zone: 'UTC',
  read: async () => ({{
    calls: [
      {{
        id: 'c-1', created_at: '2026-10-12T11:00:00Z', grant_id: 'g-1',
        client_id: 'https://helper.example.test/c', client_name: 'Desk Helper',
        client_host: 'helper.example.test', tool: 'list_my_duties', outcome: 'OK',
        correlation_id: 'corr-ui-123', identity_display_name: 'Staff 01(test)',
      }},
      {{
        id: 'c-2', created_at: '2026-10-12T10:30:00Z', grant_id: 'g-1',
        client_id: 'https://helper.example.test/c', client_name: 'Desk Helper',
        client_host: 'helper.example.test', tool: 'list_colleagues', outcome: 'INVALID_PARAMS',
        correlation_id: 'corr-ui-456', identity_display_name: 'Staff 01(test)',
      }},
    ],
    offset: 0, limit: 25, total: 2, has_more: false,
  }}),
}});
document.body.append(host);
await until('calls missing', () => host.querySelector('th'));
const headers = host.querySelectorAll('th').map(th => th.textContent.trim());
const badges = host.querySelectorAll('.badge').map(b => ({{text: b.textContent.trim(), cls: b.className}}));
const copyBtn = host.querySelectorAll('button').find(b => b.getAttribute('aria-label') === 'Copy reference corr-ui-123');
copyBtn.click();
await until('copy failed', () => copied.length);

// 2. Error state shows unavailableNote with Retry.
const errHost = mod.recentAgentCallsSection({{
  zone: 'UTC',
  read: async () => {{ throw new ApiError('SERVER_ERROR', 'Unavailable', 503); }},
}});
document.body.append(errHost);
await until('error missing', () => errHost.querySelector('.read-unavailable'));

// 3. Empty state shows quiet message.
const emptyHost = mod.recentAgentCallsSection({{
  zone: 'UTC',
  read: async () => ({{ calls: [], offset: 0, limit: 25, total: 0, has_more: false }}),
}});
document.body.append(emptyHost);
await until('empty state missing', () => emptyHost.textContent.includes('No agent calls recorded.'));

// 4. A late continuation and detached controls cannot carry call history into another session.
const reads = [];
let release;
const row = {{id: 'c', created_at: '2026-10-12T11:00:00Z', client_name: 'Helper', tool: 'read',
              outcome: 'OK', correlation_id: 'old-ref'}};
const panel = () => mod.recentAgentCallsSection({{zone: 'UTC', read: async cursor => {{
  reads.push(cursor);
  if (cursor) return new Promise(resolve => {{ release = resolve; }});
  return {{calls: [row], total: 26, has_more: true, next_cursor: 'old-position'}};
}}}});
const old = panel();
document.body.append(old);
const next = () => old.querySelectorAll('button').find(b => b.getAttribute('aria-label') === 'Next agent calls');
await until('next missing', next);
const stale = next();
stale.click();
await until('request missing', () => release);
clearSessionState();
release({{calls: [{{...row, correlation_id: 'late-ref'}}], total: 26, has_more: false}});
stale.click();
const fresh = panel();
document.body.append(fresh);
await until('new session missing', () => fresh.querySelector('th'));

console.log(JSON.stringify({{
  reads, detached: !old.isConnected, late: old.textContent.includes('late-ref'),
  headers,
  badges,
  copied,
  hasTool: host.textContent.includes('list_my_duties'),
  hasErrUnavailable: Boolean(errHost.querySelector('.read-unavailable')),
  emptyText: emptyHost.textContent,
}}));
process.exit(0);
"""
    done = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, f"stdout:\n{done.stdout}\nstderr:\n{done.stderr}"
    out = json.loads(done.stdout.strip().splitlines()[-1])
    assert out["reads"] == [None, "old-position", None]
    assert out["detached"] and not out["late"]
    assert out["headers"] == ["Time", "Account", "Agent", "Tool", "Outcome", "Reference"]
    assert out["badges"][0]["text"] == "OK" and "ok" in out["badges"][0]["cls"].split()
    assert out["badges"][1]["text"] == "INVALID PARAMS" and "warn" in out["badges"][1]["cls"].split()
    assert out["copied"] == ["corr-ui-123"]
    assert out["hasTool"] is True
    assert out["hasErrUnavailable"] is True
    assert "No agent calls recorded." in out["emptyText"]
