from __future__ import annotations

import json
from uuid import uuid4

from apps.api import models as m
from apps.api.db import transaction


def test_platform_activity_history_filters_and_signed_cursor(h):
    actor = h.seed["identities"]["admin"]
    grant_id = str(uuid4())
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.AuditEvent(department_id=h.seed["department_id"], actor_id=actor, action="support.open",
                            target_id=grant_id, reason="Synthetic support session", detail={
                                "target_type": "support", "outcome": "success", "support_grant_id": grant_id,
                            }, correlation_id="trace-activity"))

    response = h.client("operator").get("/api/platform/audit", params={
        "target_type": "support", "outcome": "success", "support_grant_id": grant_id,
        "correlation_id": "trace-activity",
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["events"][0]["action"] == "support.open"
    assert body["events"][0]["department"]
    # A cursor is only emitted for a full page. The endpoint must reject any token
    # that is changed in transit, even before a database query runs.
    first = h.client("operator").get("/api/platform/audit", params={"limit": 1})
    assert first.status_code == 200
    if first.json()["next_cursor"]:
        token = first.json()["next_cursor"]
        assert h.client("operator").get("/api/platform/audit", params={"cursor": token[:-1] + ("A" if token[-1] != "A" else "B")}).status_code == 422


def test_platform_activity_history_forwarding_requires_https_and_is_readable(h):
    assert h.client("operator").get("/api/platform/audit/forwarding").status_code == 200
    bad = h.client("operator").put("/api/platform/audit/forwarding", json={"enabled": True, "endpoint": "http://siem.invalid"})
    assert bad.status_code == 422
    good = h.client("operator").put("/api/platform/audit/forwarding", json={"enabled": True, "endpoint": "https://siem.invalid/audit"})
    assert good.status_code == 200, good.text
    assert good.json()["enabled"] is True


def test_platform_activity_history_jsonl_and_csv_exports(h):
    jsonl = h.client("operator").get("/api/platform/audit.jsonl")
    assert jsonl.status_code == 200
    assert jsonl.headers["content-type"].startswith("application/x-ndjson")
    if jsonl.content:
        assert all("seq" not in row for row in (json.loads(line) for line in jsonl.content.splitlines()))
    csv = h.client("operator").get("/api/platform/audit.csv")
    assert csv.status_code == 200
    assert csv.text.splitlines()[0].startswith("time,actor,action")
