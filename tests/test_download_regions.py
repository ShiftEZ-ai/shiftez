"""A tenant's explicit storage mismatch stops file generation, including warm and conditional reads."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import calendar_feeds, schedule_export
from packages.contracts import schemas as s
from .test_account_onboarding import APPLY, payload, people, reviewed
from .test_accounts import users_file, with_users_file
from .test_email_api import notice, staff_address
from .test_events import event
from .test_feedback_api import PNG, screenshot, submit
from .test_organisation_isolation import OTHER, tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401
from .test_quota_export_work import QUOTA
from .test_schedule_export import csv_rows, download, draft_source, issue_rota

MISMATCH = "other-private-region"


def assign(h, key):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed["organisation_id"]).data_region = key


def refused(response):
    assert response.status_code == 409
    assert response.json()["error"] == {
        "code": "INCOMPATIBLE_DATA_REGION",
        "message": "This deployment cannot provide downloads for this organisation",
        "details": None,
    }
    assert MISMATCH not in response.text
    assert "no-store" in response.headers["cache-control"]
    assert not {"content-disposition", "etag", "x-export-sha256", "x-audit-next-cursor",
                "x-audit-count", "x-diagnostics-total-causes"}.intersection(response.headers)


def unexpected_generation(*args, **kwargs):
    pytest.fail("An incompatible download reached data generation")


def new_draft(h):
    return h.shift(h.workspace("Synthetic draft"), "2026-10-07T08:00:00+03:00",
                   "2026-10-07T12:00:00+03:00")["workspace"]


def test_schedule_blocks_before_coverage_cache_or_audited_file(h, monkeypatch):
    issued, _, mine, _ = issue_rota(h)
    draft = draft_source(new_draft(h))
    assign(h, h.settings.data_regions.storage)
    assert csv_rows(download(h, "coordinator", issued))
    assert csv_rows(download(h, "coordinator", draft))
    assign(h, None)
    assert [row["Session ID"] for row in csv_rows(download(h, "staff", issued))] == [mine]
    with transaction(h.app.state.engine) as db:
        exports = select(m.AuditEvent.id).where(m.AuditEvent.action == "schedule.export")
        before = set(db.scalars(exports))
    assign(h, MISMATCH)
    monkeypatch.setattr(schedule_export, "coverage_check", unexpected_generation)
    monkeypatch.setattr(schedule_export, "_draft_shifts", unexpected_generation)
    for source in (draft, issued):
        refused(download(h, "coordinator", source, status=409))
        refused(download(h, "coordinator", source, status=409, format="xlsx", grouping=None))
    download(h, "staff", draft, status=403)
    download(h, "staff", issued, person_id=h.seed["people"][1], status=403)
    with transaction(h.app.state.engine) as db:
        assert set(db.scalars(exports)) == before


def test_diagnostics_reports_and_quotas_refuse_before_projection(h, monkeypatch):
    h.policy(QUOTA)
    issued, _, _, _ = issue_rota(h)
    draft = new_draft(h)
    workspace = f"/api/workspaces/{draft['id']}"
    reports = f"/api/reports/{issued['id']}"
    client = h.client("coordinator")
    assign(h, h.settings.data_regions.storage)
    for path in (workspace + "/quotas", workspace + "/fix-list/export",
                 reports + "?format=diagnostics_csv", reports + "?format=quotas"):
        response = client.get(path)
        assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")

    assign(h, MISMATCH)
    assert client.get(f"/api/publications/{issued['id']}").status_code == 200
    monkeypatch.setattr("apps.api.main.in_force_snapshot", unexpected_generation)
    monkeypatch.setattr("apps.api.snapshots.domain_snapshot", unexpected_generation)
    monkeypatch.setattr("apps.api.services.rota_summary.workspace_fix_list", unexpected_generation)
    for fmt in s.DIAGNOSTICS_EXPORT_FORMATS:
        refused(client.get(workspace + "/fix-list/export", params={"format": fmt}))
        refused(client.get(reports, params={"format": "diagnostics_" + fmt}))
    for fmt in ("json", "csv"):
        refused(client.get(workspace + "/quotas", params={"format": fmt}))
    for fmt in ("json", "csv", "assignments", "quotas", "ics", "print"):
        refused(client.get(reports, params={"format": fmt, "person_id": h.seed["people"][0]}))
    assert h.client("staff").get(workspace + "/quotas").status_code == 403


def test_audit_downloads_check_the_active_organisation_even_on_resume(tenants):
    h, owner, other, _ = tenants
    with transaction(owner, write=True) as db:
        db.get(m.Organisation, h.seed["organisation_id"]).data_region = None
        db.get(m.Organisation, other["organisation_id"]).data_region = h.settings.data_regions.storage
    client = h.client("auditor")
    cursor = client.get("/api/audit.jsonl").headers["x-audit-next-cursor"]
    with transaction(owner, write=True) as db:
        db.get(m.Organisation, h.seed["organisation_id"]).data_region = MISMATCH
    for path in ("/api/audit.csv", "/api/audit.jsonl"):
        refused(client.get(path))
        assert h.client(OTHER + "auditor").get(path).status_code == 200
        assert h.client("staff").get(path).status_code == 403
    refused(client.get("/api/audit.jsonl", params={"cursor": cursor}))
    assert client.get("/api/audit").status_code == 200


def test_subscription_rechecks_storage_before_render_and_conditional_response(h, monkeypatch):
    path = h.command("staff", "calendar_feed.create")["path"]
    with TestClient(h.app, base_url=h.settings.public_origin) as client:
        assign(h, None)
        first = client.get(path)
        assert first.status_code == 200 and "BEGIN:VCALENDAR" in first.text
        tag = first.headers["etag"]
        assign(h, h.settings.data_regions.storage)
        assert client.get(path, headers={"If-None-Match": tag}).status_code == 304
        before = h.get("staff", "/api/calendar-feed")
        assign(h, MISMATCH)
        monkeypatch.setattr(calendar_feeds, "feed_calendar", unexpected_generation)
        monkeypatch.setattr(calendar_feeds, "record_feed_use", unexpected_generation)
        refused(client.get(path))
        for validator in (tag, "W/" + tag, "*"):
            refused(client.get(path, headers={"If-None-Match": validator}))
        assert h.get("staff", "/api/calendar-feed") == before
        assert client.get("/calendar/invalid.ics", headers={"If-None-Match": "*"}).status_code == 404


def test_private_images_and_mail_drafts_keep_their_existing_visibility_checks(h, monkeypatch):
    staff_address(h)
    message, meeting = notice(h), event(h)
    drafts = (f"/api/content/{message['id']}/draft.eml", f"/api/events/{meeting['id']}/draft.eml")
    report = submit(h, screenshot=screenshot())
    image = f"/api/feedback/{report['id']}/screenshot"
    assign(h, h.settings.data_regions.storage)
    assert h.client("staff").get(image).content == PNG
    for path in drafts:
        assert h.client("coordinator").get(path).headers["content-type"].startswith("message/rfc822")
    assign(h, MISMATCH)
    monkeypatch.setattr("apps.api.services.email_messages._audience_targets", unexpected_generation)
    refused(h.client("staff").get(image))
    assert h.client("staff").get("/api/feedback/missing/screenshot").status_code == 404
    for path in drafts:
        refused(h.client("coordinator").get(path))
        assert h.client("staff").get(path).status_code == 403


def test_onboarding_refuses_before_issuing_any_invitations(h, tmp_path):
    h = with_users_file(h, tmp_path)
    selection = payload(people(h, 2))
    assign(h, MISMATCH)
    value, preview = reviewed(h, selection)
    assert preview["counts"]["ready"] == 2
    refused(h.client("admin").post(APPLY, json=value))
    assert users_file(h) == {}
    with transaction(h.app.state.engine) as db:
        assert not list(db.scalars(select(m.AccountLink)))
    assign(h, h.settings.data_regions.storage)
    response = h.client("admin").post(APPLY, json=value)
    assert response.status_code == 200 and len(response.json()["invitations"]) == 2
