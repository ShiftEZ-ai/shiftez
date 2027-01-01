"""Desktop display preferences through the hosted FastAPI app and synthetic sessions."""
import re
from datetime import UTC, date, datetime
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.services import hierarchical_settings as hierarchy
from .conftest import TEST_ZONE, grant_branding_editor
from .governance_support import identity
from .test_browser import browser, fill_sign_in, live_server, route_fetch, save_dialog, sign_in, wait_held  # noqa: F401
from .test_browser_access_page import sign_out
from .test_hierarchical_settings import _active_floor

pytestmark = pytest.mark.browser
PATH = "/api/settings/timezone"
TITLE = "Display timezone"
REASON = "Use the synthetic branch clock"


def account(page):
    page.get_by_role("button", name=re.compile("^Account menu, ")).click()
    return page.get_by_role("menuitem", name=TITLE, exact=True)


def open_zone(page, *, organisation=False):
    trigger = page.get_by_role("button", name=TITLE, exact=True) if organisation else account(page)
    trigger.click()
    dialog = page.get_by_role("dialog", name=TITLE, exact=True)
    expect(dialog).to_be_visible()
    return dialog


def value(dialog):
    return dialog.locator(".dialog-body strong").first


def fact(dialog, label):
    return dialog.locator(".rule-facts > div").filter(has=dialog.page.get_by_text(label, exact=True)).locator("dd").first


def level(dialog, scope):
    dialog.get_by_label("Applies to", exact=True).select_option(scope)


def editing(dialog, zone):
    action = "Override" if zone else "Inherit"
    dialog.get_by_role("button", name=action, exact=True).click()
    form = dialog.page.get_by_role("dialog", name=action + " display timezone", exact=True)
    if zone:
        form.get_by_label("Timezone", exact=True).select_option(zone)
    form.get_by_label("Reason", exact=True).fill(REASON)
    return form


def is_change(response):
    request = response.request
    return (request.method == "POST" and request.url.endswith("/api/commands")
            and request.post_data_json["kind"] == "settings.override")


def change(dialog, zone):
    form = editing(dialog, zone)
    with dialog.page.expect_response(is_change) as saved:
        save_dialog(form)
    assert saved.value.status == 200
    return saved.value.request.post_data_json, saved.value.json()


def test_first_organisation_override_undo_restores_legacy_and_preserves_other_edits(browser, live_server, h):
    grant_branding_editor(h)
    context, page = sign_in(browser, live_server, "admin", route="configuration/organisation")
    try:
        name = page.get_by_label("Organisation name", exact=True)
        name.fill("Unsaved synthetic organisation")
        dialog = open_zone(page, organisation=True)
        expect(value(dialog)).to_have_text(TEST_ZONE)
        expect(fact(dialog, "At this level")).to_have_text("Not set")
        expect(fact(dialog, "Fallback")).to_have_text("Legacy organisation timezone")
        sent, result = change(dialog, "UTC")
        assert sent == {
            "kind": "settings.override", "target_id": h.seed["department_id"], "expected_revision": 1,
            "payload": {"scope_type": "organisation", "scope_id": h.seed["organisation_id"],
                        "state": "override", "value": "UTC", "reason": REASON},
        }
        expect(value(dialog)).to_have_text("UTC")
        assert result["previous"]["undo_of"] == result["receipt_id"]
        with page.expect_response(is_change) as undo:
            page.get_by_role("button", name="Undo", exact=True).click()
        assert undo.value.status == 200
        assert undo.value.request.post_data_json == {
            **sent, "expected_revision": result["setting"]["revision"], "payload": result["previous"],
        }
        expect(value(dialog)).to_have_text(TEST_ZONE)
        expect(fact(dialog, "Fallback")).to_have_text("Legacy organisation timezone")
        assert h.get("admin", PATH + "?scope_type=organisation")["requested_state"] is None
        dialog.get_by_role("button", name="Close dialog").click()
        expect(name).to_have_value("Unsaved synthetic organisation")
    finally:
        context.close()


def test_staff_override_and_inherit_reload_with_their_sources(browser, live_server, h):
    dept = h.seed["department_id"]
    h.command("admin", "settings.override", {"scope_type": "department", "scope_id": dept, "state": "override",
                                           "value": "Europe/London", "reason": REASON}, dept, 1)
    context, page = sign_in(browser, live_server, "staff")
    try:
        dialog = open_zone(page)
        expect(dialog.locator("select[name='Applies to'] option")).to_have_text(["My account"])
        expect(value(dialog)).to_have_text("Europe/London")
        expect(fact(dialog, "Inherited from")).to_have_text("Department")
        sent, result = change(dialog, "UTC")
        assert sent["payload"]["scope_id"] == h.seed["identities"]["staff"]
        assert sent["target_id"] == dept and sent["expected_revision"] == 1
        page.reload()
        dialog = open_zone(page)
        expect(value(dialog)).to_have_text("UTC")
        expect(fact(dialog, "At this level")).to_have_text("Override")
        dialog.get_by_text("Source details", exact=True).click()
        expect(dialog.locator("time")).to_have_attribute("datetime", result["setting"]["overridden_at"])
        me = h.get("staff", "/api/me")
        assert (me["display_timezone"], me["organisation"]["timezone"]) == ("UTC", TEST_ZONE)
        sent, _ = change(dialog, None)
        assert sent["payload"] == {"scope_type": "user", "scope_id": me["identity_id"], "state": "inherit", "reason": REASON}
        assert sent["expected_revision"] == result["setting"]["revision"]
        page.reload()
        dialog = open_zone(page)
        expect(value(dialog)).to_have_text("Europe/London")
        expect(fact(dialog, "At this level")).to_have_text("Inherit")
        expect(fact(dialog, "Inherited from")).to_have_text("Department")
    finally:
        context.close()


def test_coordinator_reads_department_and_active_location_without_lock_or_edit(browser, live_server, h):
    active, inactive = h.seed["locations"][:2]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Location, inactive).active = False
    context, page = sign_in(browser, live_server, "coordinator")
    try:
        dialog = open_zone(page)
        expect(dialog.locator("option[value=organisation]")).to_have_count(0)
        level(dialog, "department")
        expect(dialog.get_by_text("Read only", exact=True)).to_be_visible()
        expect(dialog.get_by_text("Locked", exact=True)).to_have_count(0)
        expect(dialog.get_by_role("button", name="Override")).to_have_count(0)
        level(dialog, "location")
        site = dialog.get_by_label("Location", exact=True)
        expect(site.locator(f'option[value="{active}"]')).to_have_count(1)
        expect(site.locator(f'option[value="{inactive}"]')).to_have_count(0)
        with page.expect_response(lambda r: PATH in r.url and active in r.url) as read:
            site.select_option(active)
        assert parse_qs(urlsplit(read.value.url).query) == {"scope_type": ["location"], "scope_id": [active]}
        expect(dialog.get_by_text("Read only", exact=True)).to_be_visible()
        expect(dialog.get_by_role("button", name="Inherit")).to_have_count(0)
        h.get("coordinator", PATH + "?scope_type=organisation", status=403)
        h.command("coordinator", "settings.override", {"scope_type": "location", "scope_id": active,
                  "state": "inherit", "reason": REASON}, h.seed["department_id"], 1, status=403)
    finally:
        context.close()


def test_floor_lock_explains_why_a_personal_change_is_denied(browser, live_server, h, monkeypatch):
    org = h.seed["organisation_id"]
    monkeypatch.setattr(hierarchy, "now", lambda: datetime(2026, 1, 2, 12, tzinfo=UTC))
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, org)
        floor = _active_floor(db, org, h.seed["identities"]["admin"])
        floor.ends_on = date(2026, 1, 3)
        hierarchy.upsert(db, organisation_id=org, scope_type="organisation", scope_id=org,
                         setting_key="timezone", state="locked", value="UTC", compliance_floor_id=floor.id)
        floor_id = floor.id
    context, page = sign_in(browser, live_server, "staff")
    try:
        dialog = open_zone(page)
        expect(value(dialog)).to_have_text("UTC")
        expect(fact(dialog, "Locked by")).to_have_text("Organisation")
        expect(fact(dialog, "Compliance floor")).to_have_text("Active")
        expect(fact(dialog, "From")).to_have_text("2026-01-01")
        expect(fact(dialog, "Until")).to_have_text("2026-01-03 (exclusive)")
        dialog.get_by_text("Source details", exact=True).click()
        expect(fact(dialog, "Floor ID")).to_have_text(floor_id)
        expect(fact(dialog, "Lock source")).to_have_text("organisation:" + org)
        expect(dialog.get_by_role("button", name=re.compile("Override|Inherit"))).to_have_count(0)
        refusal = h.command("staff", "settings.override", {"scope_type": "user", "scope_id": h.seed["identities"]["staff"],
                            "state": "inherit", "reason": REASON}, h.seed["department_id"], 1, status=409)
        assert refusal["error"]["code"] == "SETTING_LOCKED"
    finally:
        context.close()


def test_stale_save_cannot_replace_a_newer_preference(browser, live_server, h):
    context, page = sign_in(browser, live_server, "staff")
    try:
        form = editing(open_zone(page), "UTC")
        h.command("staff", "settings.override", {"scope_type": "user", "scope_id": h.seed["identities"]["staff"],
                  "state": "override", "value": "Asia/Tokyo", "reason": REASON}, h.seed["department_id"], 1)
        with page.expect_response(is_change) as refused:
            form.locator('button[type=submit]').click()
        assert refused.value.status == 409 and refused.value.json()["error"]["code"] == "STALE_REVISION"
        expect(form.get_by_role("alert")).to_be_visible()
        expect(form.get_by_label("Reason", exact=True)).to_have_value(REASON)
        assert h.get("staff", PATH)["value"] == "Asia/Tokyo"
    finally:
        context.close()


def test_late_department_response_and_same_tab_tenant_change(browser, live_server, h):
    with transaction(h.app.state.engine, write=True) as db:
        org = m.Organisation(name="Second synthetic organisation", timezone="Asia/Tokyo", week_start=1)
        db.add(org)
        db.flush()
        dept = m.Department(organisation_id=org.id, name="Second department")
        db.add(dept)
        db.flush()
        dept_id = dept.id
    other = identity(h, "second_admin", ["admin"], department=dept_id)
    context, page = sign_in(browser, live_server, "admin")
    try:
        dialog = open_zone(page)
        change(dialog, "UTC")
        expect(value(dialog)).to_have_text("UTC")
        held = []
        pattern = "**/api/settings/timezone?scope_type=department*"
        page.route(pattern, lambda route: held.append(route))
        with page.expect_request(pattern):
            level(dialog, "department")
        expect(dialog.get_by_text("Loading timezone…")).to_be_visible()
        level(dialog, "user")
        expect(value(dialog)).to_have_text("UTC")
        wait_held(page, held)
        route = held.pop()
        response = route_fetch(route)
        assert response.json()["value"] == TEST_ZONE
        with page.expect_response(pattern):
            route.fulfill(response=response)
        expect(value(dialog)).to_have_text("UTC")
        # A second real response from this tenant arrives after the account changes.
        level(dialog, "department")
        wait_held(page, held)
        previous = held.pop()
        old_read = route_fetch(previous)
        assert old_read.json()["requested_scope_id"] == h.seed["department_id"]
        dialog.get_by_role("button", name="Close dialog").click()
        sign_out(page)
        fill_sign_in(page, "second_admin")
        with page.expect_response(lambda r: PATH in r.url and other in r.url) as read:
            dialog = open_zone(page)
        assert read.value.json()["requested_scope_id"] == other
        expect(value(dialog)).to_have_text("Asia/Tokyo")
        with page.expect_response(pattern):
            previous.fulfill(response=old_read)
        expect(value(dialog)).to_have_text("Asia/Tokyo")
        dialog.get_by_text("Source details", exact=True).click()
        expect(fact(dialog, "Requested scope")).to_have_text("user:" + other)
        expect(dialog).not_to_contain_text(h.seed["organisation_id"])
        expect(page.get_by_role("button", name="Undo", exact=True)).to_have_count(0)
        h.get("second_admin", PATH + "?scope_type=department&scope_id=" + h.seed["department_id"], status=404)
    finally:
        context.close()


def test_no_access_never_asks_for_a_timezone(browser, live_server, h):
    identity(h, "plan_reader", ["billing"])
    assert h.get("plan_reader", "/api/me")["display_timezone_read_scopes"] == []
    context, page = sign_in(browser, live_server, "plan_reader")
    try:
        seen = []
        page.on("request", lambda r: seen.append(r.url) if PATH in r.url else None)
        expect(account(page)).to_have_count(0)
        expect(page.get_by_role("menuitem", name="Sign out", exact=True)).to_be_visible()
        assert not seen
    finally:
        context.close()


def test_older_me_leaves_timezone_unresolved_without_probing_scopes(browser, live_server, h):
    context, page = sign_in(browser, live_server, "admin", route="configuration/organisation")
    try:
        def older(route):
            response = route_fetch(route)
            body = response.json()
            del body["display_timezone_read_scopes"], body["display_timezone"]
            route.fulfill(response=response, json=body)

        seen = []
        page.on("request", lambda r: seen.append(r.url) if PATH in r.url else None)
        page.route("**/api/me", older)
        page.reload()
        expect(page.get_by_text("Display timezone unresolved", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name=TITLE, exact=True)).to_have_count(0)
        expect(account(page)).to_have_count(0)
        assert not seen
    finally:
        context.close()


def test_a_refused_scope_clears_the_previous_value_and_actions(browser, live_server, h):
    context, page = sign_in(browser, live_server, "staff")
    try:
        # Simulate stale discovery only. FastAPI still authorizes every read against the real session.
        def stale_access(route):
            response = route_fetch(route)
            body = response.json()
            body["display_timezone_read_scopes"].append("department")
            route.fulfill(response=response, json=body)

        page.route("**/api/me", stale_access)
        page.reload()
        dialog = open_zone(page)
        expect(value(dialog)).to_have_text(TEST_ZONE)
        with page.expect_response(lambda r: PATH in r.url and "scope_type=department" in r.url) as denied:
            level(dialog, "department")
        assert denied.value.status == 403
        expect(dialog.get_by_text("Not available for your role.", exact=True)).to_be_visible()
        expect(dialog).not_to_contain_text(TEST_ZONE)
        expect(value(dialog)).to_have_count(0)
        expect(dialog.locator(".rule-facts")).to_have_count(0)
        expect(dialog.get_by_role("button", name=re.compile("Override|Inherit"))).to_have_count(0)
    finally:
        context.close()
