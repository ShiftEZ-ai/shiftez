"""Console › Organisations: the platform operator sets up, pauses and reactivates an organisation in the browser."""
import re
from uuid import uuid4

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .test_accounts import PASSWORD
from .test_browser import browser, expect_loaded, live_server, navigate, new_context, sign_in  # noqa: F401
from .test_browser_accounts import users_file  # noqa: F401
from .test_browser_rule_catalogue import shot
from .test_department_create import name_test_administrators

pytestmark = pytest.mark.browser
ROUTE = "console/organisations"


def reason(page, text):
    page.get_by_role("dialog").get_by_label("Reason", exact=True).fill(text)


def test_the_operator_sets_up_pauses_and_reactivates_an_organisation(users_file, browser, live_server, h):  # noqa: F811
    with transaction(h.app.state.engine, write=True) as db:
        assert db.get(m.Organisation, h.seed["organisation_id"]).timezone == "Etc/GMT-2"
        db.add(m.InstallationSetting(setting_key="default_timezone", value="Pacific/Kiritimati", state="locked"))
    context, page = sign_in(browser, live_server, "operator")
    invited, visitor = new_context(browser), None
    try:
        navigate(page, ROUTE)
        page.get_by_role("button", name="New organisation", exact=True).click()
        form = page.get_by_role("dialog")
        zone = form.get_by_label("Time zone", exact=True)
        expect(zone).to_have_value("Pacific/Kiritimati")
        expect(zone).to_be_disabled()
        form.get_by_label("Organisation name", exact=True).fill("Harbour Logistics (test)")
        form.get_by_label("First department", exact=True).fill("Night warehouse (test)")
        form.get_by_label("Administrator’s name", exact=True).fill("Avery Quill (test)")
        form.get_by_label("Administrator’s email", exact=True).fill("avery.quill@example.test")
        expect(form.get_by_label("Sign-in name", exact=True)).to_have_value("avery.quill")
        reason(page, "Synthetic new customer")
        shot(page, "platform-new-organisation")
        form.get_by_role("button", name="Create organisation", exact=True).click()
        shown = page.get_by_role("dialog").filter(has_text="Invitation link")
        link = shown.get_by_label("One-time link", exact=True).input_value()
        assert re.fullmatch(re.escape(live_server) + r"/invite/[A-Za-z0-9_-]{43}", link)
        shown.get_by_role("button", name="Done", exact=True).click()

        # The new administrator sets a password and lands in their own, empty organisation.
        visitor = invited.new_page()
        visitor.goto(link)
        visitor.get_by_label("New password", exact=True).fill(PASSWORD)
        visitor.get_by_label("Repeat new password", exact=True).fill(PASSWORD)
        visitor.get_by_role("button", name="Set password", exact=True).click()
        visitor.get_by_role("button", name="Continue", exact=True).click()
        visitor.get_by_label("Password", exact=True).fill(PASSWORD)
        visitor.get_by_role("button", name="Sign in", exact=True).click()
        expect(visitor.get_by_role("button", name=re.compile("^Account menu, .*Avery Quill"))).to_be_visible()

        page.reload()
        expect_loaded(page, ROUTE)
        row = page.get_by_role("row").filter(has_text="Harbour Logistics (test)")
        expect(row).to_contain_text("Active")
        row.get_by_role("button", name="Harbour Logistics (test)", exact=True).click()
        panel = page.get_by_role("region", name=re.compile("Harbour Logistics"))
        expect(panel.locator(".request-facts")).to_contain_text("Pacific/Kiritimati")
        expect(panel.get_by_role("button", name="Pause", exact=True)).to_be_visible()
        expect(panel.get_by_role("button", name="New invitation link")).to_have_count(0)  # the link was used
        panel.get_by_role("button", name="Pause", exact=True).click()
        reason(page, "Synthetic agreement ended")
        page.get_by_role("dialog").get_by_role("button", name="Pause", exact=True).click()
        expect(row).to_contain_text("Paused")
        facts = panel.locator(".request-facts")
        expect(facts.get_by_text("Paused days", exact=True)).to_be_visible()
        expect(facts.get_by_text("Reason", exact=True)).to_have_count(0)
        expect(panel).not_to_contain_text("Synthetic agreement ended")
        shot(page, "platform-organisation-paused")
        visitor.reload()
        expect(visitor.get_by_text(re.compile("Access for your organisation is paused"))).to_be_visible()

        panel.get_by_role("button", name="Reactivate", exact=True).click()
        reason(page, "Synthetic agreement renewed")
        page.get_by_role("dialog").get_by_role("button", name="Reactivate", exact=True).click()
        expect(row).to_contain_text("Active")
        expect(panel.locator(".history-list li")).to_have_count(3)
        expect(panel).not_to_contain_text(re.compile("Synthetic agreement (ended|renewed)"))
        shot(page, "platform-organisation-panel")
        visitor.reload()
        expect(visitor.get_by_role("button", name=re.compile("^Account menu, .*Avery Quill"))).to_be_visible()
    finally:
        invited.close()
        context.close()


def test_new_organisation_form_allows_an_explicit_zone_with_no_installation_default(browser, live_server, monkeypatch):
    monkeypatch.delenv("ROTA_DEFAULT_TIMEZONE", raising=False)
    context, page = sign_in(browser, live_server, "operator")
    try:
        navigate(page, ROUTE)
        page.get_by_role("button", name="New organisation", exact=True).click()
        zone = page.get_by_role("dialog").get_by_label("Time zone", exact=True)
        expect(zone).to_have_value("UTC")
        zone.click()
        picker = page.locator(".picker")
        picker.get_by_role("combobox").fill("tokyo")
        picker.get_by_role("option", name="Asia/Tokyo").click()
        expect(zone).to_have_value("Asia/Tokyo")
    finally:
        context.close()


def test_the_operator_adds_a_test_department_to_their_own_organisation(browser, live_server, h):  # noqa: F811
    name_test_administrators(h)
    context, page = sign_in(browser, live_server, "operator")
    try:
        navigate(page, ROUTE)
        row = page.get_by_role("row").filter(has_text="yours")
        row.get_by_role("button").first.click()
        panel = page.locator("aside.dock, aside").filter(has_text="Week starts on")
        expect(panel.get_by_role("button", name="New department", exact=True)).to_be_visible()
        expect(panel.get_by_role("button", name="Pause", exact=True)).to_have_count(0)
        panel.get_by_role("button", name="New department", exact=True).click()
        form = page.get_by_role("dialog")
        expect(form.get_by_label("Time zone", exact=True)).to_have_count(0)
        form.get_by_label("Department name", exact=True).fill("Second ward (test)")
        form.get_by_role("combobox", name="First administrator", exact=True).select_option(value=h.seed["identities"]["admin"])
        reason(page, "Synthetic second department")
        shot(page, "platform-new-department")
        form.get_by_role("button", name="Create department", exact=True).click()
        expect(page.get_by_text("Second ward (test) created.")).to_be_visible()
        expect(row.get_by_role("cell").filter(has_text=re.compile("^2$"))).to_have_count(1)
    finally:
        context.close()


def test_an_administrator_has_no_console(browser, live_server):  # noqa: F811
    context, page = sign_in(browser, live_server, "admin")
    try:
        expect(page.get_by_role("link", name="Console", exact=True)).to_have_count(0)
        page.evaluate("location.hash='console'")
        expect(page.get_by_text("Restricted page")).to_be_visible()
    finally:
        context.close()


def test_the_organisation_console_follows_cursor_pages(browser, live_server):
    context, page = sign_in(browser, live_server, "operator")
    requests = []
    try:
        def organisations(route):
            query = route.request.url.split("?", 1)[1] if "?" in route.request.url else ""
            requests.append(query)
            start = 50 if "cursor=next" in query else 0
            rows = [{"id": str(uuid4()), "name": f"Synthetic organisation {n}", "timezone": "UTC", "week_start": 0,
                     "created_at": "2026-01-01T00:00:00Z", "paused_at": None, "paused_reason": None,
                     "departments": 1, "sign_ins": 1, "last_sign_in_at": None, "own": False, "first_admin": None}
                    for n in range(start + 1, min(start + 50, 51) + 1)]
            route.fulfill(json={"organisations": rows, "total": 51, "next_cursor": "next" if start == 0 else None})

        page.route(re.compile(r"/api/platform/organisations(?:\?.*)?$"), organisations)
        navigate(page, ROUTE)
        assert len(requests) == 2 and "cursor=next" in requests[1]
        # During a rolling upgrade the old list is still readable, but cannot supply creation defaults.
        expect(page.get_by_role("button", name="New organisation", exact=True)).to_be_disabled()
        page.get_by_role("button", name="Next page", exact=True).click()
        expect(page.get_by_role("row").filter(has_text="Synthetic organisation 51")).to_be_visible()
    finally:
        context.close()
