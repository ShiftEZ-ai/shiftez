"""Support access in the browser: ask, approve, read under the bar, leave, and lose it at once."""
import re
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from playwright.sync_api import expect

from packages.contracts.schemas import SUPPORT_LIMITS

from .test_accounts import PASSWORD, anonymous, token_of
from .test_browser import (  # noqa: F401
    browser,
    expect_loaded,
    live_server,
    navigate,
    new_context,
    sign_in,
)
from .test_browser_accounts import users_file  # noqa: F401
from .test_browser_rule_catalogue import shot
from .test_platform_organisations import PATH, REASON, value

pytestmark = pytest.mark.browser


def confirm(page, label):
    dialog = page.get_by_role("dialog").last
    dialog.get_by_label("Reason", exact=True).fill(REASON)
    dialog.get_by_role("button", name=label, exact=True).click()


def as_harbour_admin(page, server, password=PASSWORD):
    page.goto(server)
    page.get_by_label("Username or email", exact=True).fill("avery.quill")
    page.get_by_role("button", name="Continue", exact=True).click()
    page.get_by_label("Password", exact=True).fill(password)
    page.get_by_role("button", name="Sign in", exact=True).click()
    expect(page.get_by_role("button", name=re.compile("^Account menu, .*Avery Quill"))).to_be_visible()


@pytest.fixture
def harbour(users_file, live_server, h):  # noqa: F811
    object.__setattr__(h.settings, "identity_users_file", str(users_file))  # the server under test reads it from its environment
    made = h.client("operator").post(PATH, json=value())
    assert made.status_code == 200, made.text
    accepted = anonymous(h).post("/api/account-links/" + token_of(made.json()), json={"password": PASSWORD})
    assert accepted.status_code == 200, accepted.text
    return made.json()["organisation"]["id"]


def test_support_reads_only_what_the_organisation_approved(harbour, browser, live_server, h):  # noqa: F811
    context, page = sign_in(browser, live_server, "operator")
    theirs = new_context(browser)
    try:
        def panel():
            navigate(page, "console/organisations")
            page.get_by_role("button", name="Harbour Logistics (test)", exact=True).click()
            return page.locator(".support-access")

        support = panel()
        support.get_by_role("button", name="Request access", exact=True).click()
        dialog = page.get_by_role("dialog").last
        duration = dialog.get_by_label("For", exact=True)
        expect(duration).to_have_value(str(SUPPORT_LIMITS["minutes"]))
        minutes = SUPPORT_LIMITS["minimum_minutes"]
        duration.select_option(str(minutes))
        ticket = "CASE-SYNTHETIC-3659"
        dialog.get_by_label("Ticket or case reference", exact=True).fill(ticket)
        dialog.get_by_label("Justification", exact=True).fill(REASON)
        shot(page, "support-request")
        dialog.get_by_role("button", name="Send request", exact=True).click()
        expect(support).to_contain_text("Waiting for an answer")
        expect(support).not_to_contain_text(ticket)
        expect(support).not_to_contain_text(REASON)
        expect(support.get_by_role("button", name="Open", exact=True)).to_have_count(0)

        admin = theirs.new_page()
        as_harbour_admin(admin, live_server)
        navigate(admin, "access/support")
        row = admin.get_by_role("row").filter(has_text="Night warehouse (test)")
        expect(row).to_contain_text(ticket)
        expect(row).to_contain_text(REASON)
        expect(row).to_contain_text(f"{minutes} minutes")
        shot(admin, "support-organisation-pending")
        row.get_by_role("button", name="Approve", exact=True).click()
        # Whoever approves is told how much an auditor reads.
        expect(admin.get_by_role("dialog").last).to_contain_text("away, not why")
        shot(admin, "support-approve")
        confirm(admin, "Approve")
        expect(row).to_contain_text("Approved")

        page.reload()
        support = panel()
        expect(support).to_contain_text("Until")
        shot(page, "support-operator-open")
        support.get_by_role("button", name="Open", exact=True).click()
        bar = page.get_by_role("region", name="Support access")
        expect(bar).to_contain_text("Harbour Logistics (test) · Night warehouse (test)")
        expect(page.get_by_role("button", name=re.compile("^Console"))).to_have_count(0)
        shot(page, "support-session")
        bar.get_by_role("button", name="Leave", exact=True).click()
        expect(page.get_by_role("button", name=re.compile("^Console"))).to_have_count(1)
        expect(bar).to_have_count(0)

        panel().get_by_role("button", name="Open", exact=True).click()
        expect(bar).to_be_visible()
        row.get_by_role("button", name="End access", exact=True).click()
        confirm(admin, "End access")
        expect(row).to_contain_text("Ended")
        # The open page loses it without being touched.
        expect(page.get_by_text(re.compile("Support access to that organisation has ended"))).to_be_visible(timeout=20_000)
        expect(page.get_by_text("Night warehouse (test)")).to_have_count(0)
        shot(page, "support-ended")
    finally:
        theirs.close()
        context.close()


def test_a_paused_organisations_sign_in_screen_can_sign_out(harbour, browser, live_server, h):  # noqa: F811
    context = new_context(browser)
    try:
        page = context.new_page()
        as_harbour_admin(page, live_server)
        assert h.client("operator").post(f"{PATH}/{harbour}/pause", json={"reason": REASON}).status_code == 200
        page.reload()
        expect(page.get_by_text(re.compile("Access for your organisation is paused"))).to_be_visible()
        shot(page, "paused-sign-out")
        with page.expect_response(re.compile("/auth/logout")) as answer:
            page.get_by_role("button", name="Sign out", exact=True).click()
        assert answer.value.status == 200
        assert h.client("operator").post(f"{PATH}/{harbour}/reactivate", json={"reason": REASON}).status_code == 200
        page.reload()
        expect(page.get_by_role("heading", name="Sign in", exact=True)).to_be_visible()
        expect(page.get_by_text(re.compile("is paused"))).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize("department_pages", [1, 2, 3])
def test_platform_support_follows_cursor_pages(harbour, browser, live_server, department_pages):  # noqa: F811
    context, page = sign_in(browser, live_server, "operator")
    requests = []
    try:
        def support(route):
            query = parse_qs(urlsplit(route.request.url).query)
            requests.append(query)
            start = 50 if query.get("cursor") == ["next"] else 0
            department_page = int(query.get("department_cursor", ["1"])[0])
            grants = [{"id": str(uuid4()), "department": f"Synthetic department {n}", "requested_by": None, "mine": True,
                       "reason": None, "ticket": None, "justification": None, "duration_minutes": 15,
                       "scope": "read_only", "scoped_actions": [], "write_enabled": False,
                       "state": "ended", "created_at": "2026-01-01T00:00:00Z",
                       "decided_by": None, "decided_at": None, "expires_at": None, "ended_at": "2026-01-01T01:00:00Z"}
                      for n in range(start + 1, min(start + 50, 51) + 1)]
            departments = [{"id": str(uuid4()), "name": f"Synthetic department {1 + (department_page - 1) * 50}"}]
            route.fulfill(json={"departments": departments, "grants": grants, "max_minutes": 17,
                                "next_cursor": "next" if start == 0 else None,
                                "departments_next_cursor": str(department_page + 1)
                                if department_page < department_pages else None})

        page.route(re.compile(r"/api/platform/organisations/.*/support"), support)
        navigate(page, "console/organisations")
        page.get_by_role("button", name="Harbour Logistics (test)", exact=True).click()
        expect(page.get_by_text("Synthetic department 51", exact=False)).to_be_visible()
        expect(page.locator(".support-access li")).to_have_count(51)
        page.get_by_role("button", name="Request access", exact=True).click()
        expect(page.get_by_label("For", exact=True)).to_have_value("17")
        options = page.get_by_label("Department", exact=True).locator("option:not([disabled])")
        expect(options).to_have_text([f"Synthetic department {1 + n * 50}" for n in range(department_pages)])
        assert len(requests) == max(2, department_pages) and requests[1].get("cursor") == ["next"], requests
    finally:
        context.close()
