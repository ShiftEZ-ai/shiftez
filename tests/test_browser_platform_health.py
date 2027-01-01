"""The operator's Health tab reads one redacted observation at a time."""
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from .test_browser import (browser, expect_loaded, live_server, navigate, reads_settled,  # noqa: F401
                           sign_in, wait_held)
from .test_browser_phone_scope import PHONE, notice
from .test_operator_console import PATH, PRIVATE, world  # noqa: F401

pytestmark = pytest.mark.browser
ROUTE = "console/overview"
OVERVIEW = re.compile(rf"{PATH}(?:\?.*)?$")


def test_health_is_a_separate_read_only_tab_for_the_operator(browser, live_server, world):
    context, page = sign_in(browser, live_server, "operator")
    paths = []
    page.on("request", lambda r: paths.append((r.method, urlsplit(r.url).path)))
    try:
        navigate(page, "console")
        organisations = page.get_by_role("tab", name="Organisations", exact=True)
        expect(organisations).to_have_attribute("aria-selected", "true")
        expect(page.get_by_role("button", name="New organisation", exact=True)).to_be_visible()
        assert ("GET", PATH) not in paths
        paths.clear()
        page.get_by_role("tab", name="Health", exact=True).press("Enter")
        expect_loaded(page, ROUTE)
        panel = page.get_by_role("tabpanel", name="Health")
        expect(panel.get_by_text("View only")).to_be_visible()
        expect(panel.get_by_text("New organisation")).to_have_count(0)
        row = panel.get_by_role("row").filter(has_text=world.second["organisation_id"])
        for words in ("Active", "1 queued", "2 running", "Oldest", "1 expired lease", "1 waiting for recovery",
                      "1 failed in 24 h", "2 due", "2 retrying", "Lag", "1 failed (queued in last 24 h)", "No plan"):
            expect(row).to_contain_text(words)
        text = panel.inner_text()
        assert not any(marker in text for marker in PRIVATE.values())
        assert "Second synthetic organisation" not in text
        assert [(method, path) for method, path in paths if path.startswith((
            "/api/console/", "/api/platform/organisations", "/api/billing"))] == [("GET", PATH)]
        organisations.press("Space")
        expect_loaded(page, "console/organisations")
        expect(page.get_by_role("button", name="New organisation", exact=True)).to_be_visible()
    finally:
        context.close()


def test_health_pages_use_the_returned_cursor_and_refresh_the_page_in_view(browser, live_server, h):
    data = h.get("operator", PATH)
    first = data["organisations"][0]
    cursor = "00000000-0000-4000-8000-000000000012"
    last = "00000000-0000-4000-8000-000000000013"
    plan = {"status": "trial", "plan_id": "00000000-0000-4000-8000-000000000014",
            "usage": {"people": {"used": 7, "limit": 10}, "departments": {"used": 2, "limit": None}}}
    requested = []

    def overview(route):
        query = parse_qs(urlsplit(route.request.url).query)
        requested.append(query)
        jobs = {**first["jobs"], "running": 1, "running_jobs_without_lease_start": 1}
        row = {**first, "id": last, "paused": True, "plan": plan, "jobs": jobs} if query else {**first, "plan": None}
        route.fulfill(json={**data, "organisations": [row], "next_after_id": None if query else cursor,
                            "build": {**data["build"], "deployed_release_id": "0.3.0", "commit": "abcdef1", "image_digest": None},
                            "worker_state": {"worker_liveness": "running", "workers_running": 2, "worker_health": "unknown",
                                             "worker_health_reason": "unreported_version", "worker_last_seen_age_seconds": 64},
                            "operational_faults": {"database_connection_quarantined": 3},
                            "rate_limits": {"active_counters": 6, "peak_hits": 42}})

    context, page = sign_in(browser, live_server, "operator")
    try:
        page.route(OVERVIEW, overview)
        navigate(page, ROUTE)
        panel = page.get_by_role("tabpanel", name="Health")
        for words in ("Release 0.3.0", "Commit abcdef1", "Image unknown", "Health unknown", "2 running",
                      "Version not reported", "Last seen 1 min 4 s ago", "Database connection quarantined 3",
                      "6 active counters", "Peak 42 hits"):
            expect(panel).to_contain_text(words)
        expect(panel).not_to_contain_text("refusals")
        expect(panel.get_by_role("row").filter(has_text=first["id"])).to_contain_text("Unknown")
        next_page = panel.get_by_role("button", name="Next page")
        next_page.press("Enter")
        row = panel.get_by_role("row").filter(has_text=last)
        for words in ("Paused", "1 without a lease start", "Trial", plan["plan_id"], "Active people 7 of 10", "Departments 2 · No limit"):
            expect(row).to_contain_text(words)
        expect(panel.get_by_role("region", name="Scrollable data table")).to_be_focused()
        expect(panel).not_to_contain_text(first["id"])
        expect(next_page).to_be_disabled()
        with page.expect_response(OVERVIEW):
            panel.get_by_role("button", name="Refresh", exact=True).click()
        reads_settled(page)
        expect(row).to_be_visible()
        panel.get_by_role("button", name="Previous page").click()
        expect(panel).to_contain_text(first["id"])
        assert requested == [{}, {"after_id": [cursor]}, {"after_id": [cursor]}, {}]
    finally:
        context.close()


def test_refresh_supersedes_a_late_page_and_a_refusal_clears_the_snapshot(browser, live_server, h):
    data = h.get("operator", PATH)
    organisation = data["organisations"][0]["id"]
    context, page = sign_in(browser, live_server, "operator")
    held = []
    try:
        page.route(OVERVIEW, lambda r: r.fulfill(json={**data, "next_after_id": organisation}), times=1)
        navigate(page, ROUTE)
        page.route(OVERVIEW, lambda r: held.append(r))
        panel = page.get_by_role("tabpanel", name="Health")
        panel.get_by_role("button", name="Next page").click()
        wait_held(page, held)
        expect(panel).to_contain_text("Updating health")
        refresh = panel.get_by_role("button", name="Refresh", exact=True)
        refresh.click()
        wait_held(page, held, count=2)
        held.pop().fulfill(json={**data, "organisations": []})
        expect(panel).to_contain_text("No organisations to show.")
        held.pop().fulfill(json=data)
        reads_settled(page)
        expect(panel).not_to_contain_text(organisation)
        refresh.click()
        wait_held(page, held)
        held.pop().fulfill(status=500, json={"error": {"code": "SERVER_ERROR", "message": "Service unavailable"}})
        expect(panel).to_contain_text("The list has not been updated.")
        panel.get_by_role("button", name="Retry loading platform health").click()
        wait_held(page, held)
        held.pop().fulfill(json=data)
        expect(panel).to_contain_text(organisation)
        refresh.click()
        wait_held(page, held)
        held.pop().fulfill(status=403, json={"error": {"code": "FORBIDDEN", "message": "Forbidden"}})
        expect(page.locator("#main")).to_have_text("Not available for your role.")
        expect(page.locator("#main")).not_to_contain_text(organisation)
    finally:
        context.close()


@pytest.mark.parametrize("phone", [False, True])
def test_no_health_read_for_an_admin_or_an_operator_on_a_phone(browser, live_server, phone):
    context, page = (sign_in(browser, live_server, "operator", PHONE, phone_notice=True) if phone
                     else sign_in(browser, live_server, "admin"))
    requests = []
    try:
        page.on("request", lambda r: requests.append(urlsplit(r.url).path))
        page.evaluate("route => location.hash = route", ROUTE)
        if phone:
            notice(page, "Console")
        else:
            expect(page.get_by_text("Restricted page")).to_be_visible()
        expect(page.get_by_role("tab", name="Health")).to_have_count(0)
        assert PATH not in requests
    finally:
        context.close()
