"""Bulk planner records obey workspace read authority and reflect each stored check."""
import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .governance_support import identity


@pytest.fixture(params=["h", pytest.param("pg", marks=pytest.mark.postgres)], ids=["sqlite", "postgres"])
def planner_harness(request):
    return request.getfixturevalue(request.param)


def test_only_planning_readers_get_draft_sessions_and_issues_from_any_endpoint(planner_harness):
    h = planner_harness
    name, finding = "Private draft planner records", "Private draft finding"
    created = h.shift(h.workspace(name))
    workspace = created["workspace"]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, workspace["id"]).validation = {"findings": [
            {"code": "SYNTHETIC_PRIVATE_FINDING", "severity": "error", "message": finding}]}
    # An administrator holds every department role; auditor, developer and installation admin are only ever granted.
    held = {role: {role} for role in s.ROLE_NAMES} | {"admin": set(s.ROLE_NAMES) - s.EXPLICIT_ROLES}
    # Pin the product policy first.  Endpoint parity alone can pass when every
    # endpoint accidentally shares the same permissive or restrictive bug.
    canonical_readers = {"admin", *s.PERMISSIONS["planning.read"]}
    expected_status = {role: 200 if role in canonical_readers else 403 for role in s.ROLE_NAMES}
    readers = {role for role, status in expected_status.items() if status == 200}
    assert readers and readers < set(s.ROLE_NAMES)
    for role in s.ROLE_NAMES:
        if role not in h.seed["identities"]:
            identity(h, role, [role])
        client = h.client(role)
        status = expected_status[role]
        replies = {path: client.get(path) for path in ("/api/workspaces", "/api/workspaces/" + workspace["id"])}
        for collection in ("sessions", "issues"):
            selection = {"collection": collection}
            for path, payload in (("/api/bulk/resolve", selection), ("/api/bulk/rows", {"selection": selection})):
                if (path, collection) == ("/api/bulk/rows", "issues"):
                    payload["columns"] = ["code", "message"]
                replies[f"{path} {collection}"] = client.post(path, json=payload)
        assert {path: reply.status_code for path, reply in replies.items()} == dict.fromkeys(replies, status), role
        if status == 200:
            shown = {path: reply.json() for path, reply in replies.items()}
            assert [row["id"] for row in shown["/api/workspaces"]["workspaces"]] == [workspace["id"]], role
            assert shown["/api/workspaces/" + workspace["id"]]["workspace"]["id"] == workspace["id"], role
            issue, = shown["/api/bulk/rows issues"]["rows"]
            assert (issue["code"], issue["message"]) == ("SYNTHETIC_PRIVATE_FINDING", finding), role
            for collection, ident in (("sessions", created["shift_id"]), ("issues", issue["id"])):
                for path, rows in (("/api/bulk/resolve", "sample"), ("/api/bulk/rows", "rows")):
                    reply = shown[f"{path} {collection}"]
                    assert (reply["count"], [row["id"] for row in reply[rows]]) == (1, [ident]), (role, path, collection)
        else:
            for path, reply in replies.items():
                assert reply.json()["error"]["code"] == "FORBIDDEN", (role, path)
                private = (name, finding, workspace["id"], created["shift_id"])
                assert not [text for text in private if text in reply.text], (role, path)
        collections = client.get("/api/bulk/collections")
        # The collection catalogue itself is readable by ordinary department members. It must omit private
        # planning collections for them, while a billing-only account is refused at the route boundary.
        collections_status = 403 if role == s.BILLING_ROLE else 200
        assert collections.status_code == collections_status, role
        if collections.status_code == 200:
            visible = set(collections.json()["collections"])
            assert (visible & {"sessions", "issues"} == {"sessions", "issues"}) == (role in readers), role
        else:
            assert collections.json()["error"]["code"] == "FORBIDDEN", role


def test_issue_pages_reflect_new_and_disappearing_findings_without_workspace_revision(planner_harness):
    h = planner_harness
    workspace = h.workspace("Checks change without editing the draft")
    client = h.client("coordinator")
    selection = {"collection": "issues"}
    one = {"code": "SYNTHETIC_FIRST", "severity": "error", "message": "First current finding"}
    two = {"code": "SYNTHETIC_SECOND", "severity": "warning", "message": "New current finding"}
    for findings in ([], [one], [one, two], [two], []):
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Workspace, workspace["id"])
            assert row.revision == workspace["revision"]
            row.validation = {"findings": findings, "evaluated_at": "2026-10-03T06:00:00+00:00"}
        resolved = client.post("/api/bulk/resolve", json=selection)
        assert resolved.status_code == 200, resolved.text
        expected_ids = {row["id"] for row in resolved.json()["sample"]}
        assert resolved.json()["count"] == len(findings)
        returned = []
        for offset in range(max(1, len(findings))):
            page = client.post("/api/bulk/rows", json={"selection": selection,
                "columns": ["code", "message"], "offset": offset, "limit": 1})
            assert page.status_code == 200, page.text
            assert page.json()["count"] == len(findings)
            returned.extend(page.json()["rows"])
        assert {row["id"] for row in returned} == expected_ids
        assert {(row["code"], row["message"]) for row in returned} == {
            (finding["code"], finding["message"]) for finding in findings}
