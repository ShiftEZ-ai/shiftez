"""Bulk expansion must authorize intent before disclosing target values or revisions."""
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from .governance_support import identity


REASON = "Synthetic bulk access-boundary regression"


def preview(h, role, value):
    response = h.client(role).post("/api/commands/preview", json={"kind": "bulk.apply", "payload": value})
    assert response.status_code == 200, response.text
    return response.json()


def service_change(row, *, revision=None, changes=None):
    return {"item_kind": "catalogue.update", "common": {"catalogue": "services"}, "reason": REASON,
        "items": [{"target_id": row["id"], "expected_revision": row["revision"] if revision is None else revision,
                   "changes": changes or [{"field": "description", "value": "Synthetic changed description"}]}]}


def test_wrong_role_is_refused_before_catalogue_name_and_revision_are_disclosed(h):
    row = h.configure("services", {"name": "Synthetic hidden catalogue target", "starts_on": "2020-01-01"})["record"]
    value = service_change(row, revision=999)
    check = preview(h, "staff", value)
    issue = check["items"][0]["issues"][0]
    assert issue["code"] == "FORBIDDEN"
    assert row["name"] not in str(check) and "current_revision" not in str(check)
    assert not check["items"][0].get("record")


def test_noop_tag_action_still_checks_its_role_and_never_returns_the_target(h):
    row = h.configure("services", {"name": "Synthetic untagged hidden service", "starts_on": "2020-01-01"})["record"]
    value = service_change(row, changes=[{"action": "tag", "how": "set", "value": []}])
    check = preview(h, "staff", value)
    assert check["items"][0]["issues"][0]["code"] == "FORBIDDEN"
    assert not check["items"][0].get("record") and row["name"] not in str(check)
    result = h.command("staff", "bulk.apply", value, status=409)
    assert result["error"]["code"] == "FORBIDDEN"


def test_unprivileged_preview_fingerprint_does_not_encode_hidden_target_revisions(h):
    row = h.configure("services", {"name": "Synthetic revision-private service", "starts_on": "2020-01-01"})["record"]
    value = service_change(row, revision=999)
    before = preview(h, "staff", value)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Service, row["id"]).revision += 1
    after = preview(h, "staff", value)
    assert before["source_fingerprint"] == after["source_fingerprint"]


def test_identity_scope_is_checked_before_its_revision_or_fingerprint_is_disclosed(h):
    with transaction(h.app.state.engine, write=True) as db:
        department = m.Department(organisation_id=h.seed["organisation_id"], name="Synthetic other department")
        db.add(department)
        db.flush()
        department_id = department.id
    target = identity(h, "other_department_identity", ["staff"], department=department_id)
    value = {"item_kind": "identity.disable", "reason": REASON,
             "items": [{"target_id": target, "expected_revision": 999}]}
    check = preview(h, "admin", value)
    assert check["items"][0]["issues"][0]["code"] == "OPERATOR_REQUIRED"
    assert "current_revision" not in str(check) and "Fictional other_department_identity" not in str(check)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, target).revision += 1
    again = preview(h, "admin", value)
    assert check["source_fingerprint"] == again["source_fingerprint"]
    h.command("admin", "identity.disable", {"reason": REASON}, target, 999, status=403)


def test_action_only_credentialing_does_not_require_the_unused_people_edit_role(h):
    person = h.get("admin", "/api/catalogues")["people"][0]
    service = h.configure("services", {"name": "Synthetic authorised child action", "starts_on": "2020-01-01"})["record"]
    value = {"item_kind": "catalogue.update", "common": {"catalogue": "people"}, "reason": REASON,
        "items": [{"target_id": person["id"], "expected_revision": person["revision"], "changes": [
            {"action": "authorise", "value": {"service_id": service["id"], "starts_on": "2026-10-01"}}]}]}
    check = preview(h, "credentialer", value)
    assert check["counts"]["ready"] == 1, check
    result = h.command("credentialer", "bulk.apply", value)
    assert result["count"] == 1
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.Eligibility.id).where(m.Eligibility.person_id == person["id"],
            m.Eligibility.service_id == service["id"]))


def test_bulk_cover_preview_redacts_row_impacts_and_narrows_scope_for_limited_readers(h, monkeypatch):
    from apps.api.services import catalogue_preview
    from .test_catalogue_preview import _build_grant_lifecycle_fixture

    grant, duties = _build_grant_lifecycle_fixture(h)
    body = {
        "reason": REASON,
        "items": [{
            "item_kind": "grant.revoke",
            "target_id": grant["id"],
            "expected_revision": grant["revision"],
            "payload": {"ends_on": "2026-10-05", "reason": REASON},
        }],
    }
    limited = preview(h, "credentialer", body)
    assert limited["counts"]["ready"] == 1
    assert limited["cover_limited"] is True
    assert limited["published_impact"] == limited["draft_impact"] == {"count": 0, "sessions": []}
    for row in (*limited["rows"], *limited["items"]):
        for reply in row.get("results", ()):
            assert "published_impact" not in reply
            assert "draft_impact" not in reply
    assert all(duty not in str(limited) for duty in duties.values())

    team = preview(h, "cover-review", body)
    assert team["counts"]["ready"] == 1
    assert team["cover_limited"] is False
    assert any("published_impact" in reply for row in team["rows"] for reply in row.get("results", ()))
    assert [row["shift_id"] for row in team["published_impact"]["sessions"]] == [duties["published"]]
    assert [row["shift_id"] for row in team["draft_impact"]["sessions"]] == [duties["draft"]]

    seen = []
    original_scope = catalogue_preview.scope

    def record_scope(db, actor, *, day=None, cover_only=False):
        rows, totals = original_scope(db, actor, day=day, cover_only=cover_only)
        seen.append((cover_only, len(rows), totals["workspace_count"]))
        return rows, totals

    monkeypatch.setattr(catalogue_preview, "scope", record_scope)
    person = h.get("admin", "/api/catalogues")["people"][0]
    mixed = {
        "reason": REASON,
        "items": [
            body["items"][0],
            {"item_kind": "catalogue.update", "target_id": person["id"], "expected_revision": person["revision"],
             "payload": {"catalogue": "people"}, "changes": [{"field": "title", "value": "Synthetic title"}]},
        ],
    }
    mixed_limited = preview(h, "credentialer", mixed)
    assert seen == [(True, 0, 0)]
    for row in (*mixed_limited["rows"], *mixed_limited["items"]):
        for reply in row.get("results", ()):
            assert "published_impact" not in reply
            assert "draft_impact" not in reply

