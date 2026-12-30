"""Live Rules-screen proof for quiet and active organisation-floor states."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def _floor_response(floors):
    return {"floors": floors, "can_manage": False}


def _active_floor(name="Synthetic rest floor"):
    return {
        "id": "synthetic-floor",
        "name": name,
        "kind": "min_rest",
        "status": "active",
        "starts_on": "2026-01-01",
        "ends_on": None,
        "definition": {"rule": {"kind": "min_rest", "hours": 11}, "scope": {}},
    }


def test_rules_stays_quiet_when_no_active_org_floor(browser, live_server):
    context, page = sign_in(browser, live_server, "coordinator", route="rules")
    try:
        page.route("**/api/organisation/compliance-floors", lambda route: route.fulfill(json=_floor_response([])))
        page.reload(wait_until="domcontentloaded")
        expect(page.locator(".org-floors-group")).to_have_count(0)
    finally:
        context.close()


def test_rules_shows_locked_read_only_org_floor(browser, live_server):
    errors = []
    context, page = sign_in(browser, live_server, "coordinator", route="rules")
    try:
        page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
        page.route("**/api/organisation/compliance-floors", lambda route: route.fulfill(json=_floor_response([
            _active_floor(), {**_active_floor("Synthetic retired floor"), "status": "retired"},
        ])))
        page.reload(wait_until="domcontentloaded")
        group = page.locator(".org-floors-group")
        expect(group).to_contain_text("Organisation compliance floors")
        expect(group).to_contain_text("1 active")
        expect(group).to_contain_text("Synthetic rest floor")
        expect(group).to_contain_text("At least 11 hours rest between duties.")
        expect(group.locator(".org-floor-row")).to_have_count(1)
        expect(group.get_by_role("button", name="Manage in Organisation")).to_have_count(0)
        expect(group.locator("button")).to_have_count(1)  # help popover only
        assert not [error for error in errors if "Content Security Policy" in error]
    finally:
        context.close()
