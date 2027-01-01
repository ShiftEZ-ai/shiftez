"""Desktop organisation management and support decisions against the prebuilt v2 app."""

import pytest
from playwright.sync_api import expect

from tests.conftest import TEST_PASSWORD
from tests.test_accounts import PASSWORD
from tests.test_browser import new_context
from tests.test_browser_accounts import users_file  # noqa: F401
from tests.test_browser_support_access import harbour  # noqa: F401
from tests.test_platform_organisations import PATH, REASON
from tests.test_support_access import ask

pytest_plugins = ("tests.test_browser",)
pytestmark = pytest.mark.browser


def open_desktop(context, origin, username, password, route):
    response = context.request.post(
        f"{origin}/auth/login",
        data={"username": username, "password": password},
        headers={"origin": origin},
    )
    assert response.ok, response.status
    page = context.new_page()
    page.goto(f"{origin}/v2/#/{route}", wait_until="domcontentloaded")
    return page


def test_confirm_organisation_changes(harbour, browser, live_server, h):  # noqa: F811
    ask(h, harbour)
    context = new_context(browser)
    try:
        page = open_desktop(
            context, live_server, "operator", TEST_PASSWORD, "console/organisations"
        )
        row = page.get_by_role("row").filter(has_text="Harbour Logistics (test)")
        expect(row).to_contain_text("Active")
        with page.expect_response(f"{live_server}{PATH}/{harbour}") as detail:
            row.get_by_role("button", name="Manage").click()
        assert detail.value.ok and detail.value.request.method == "GET"
        panel = page.get_by_role("dialog", name="Organisation management")
        expect(panel.get_by_text("Europe/Dublin")).to_be_visible()
        expect(panel.get_by_role("button", name="Withdraw")).to_be_visible()
        expect(panel).not_to_contain_text(REASON)
        panel.get_by_role("button", name="Pause", exact=True).click()
        panel.get_by_label("Bill during pause").check()
        panel.get_by_label("Reason").fill("Synthetic agreement ended")
        panel.get_by_role("button", name="Confirm pause").click()
        expect(row).to_contain_text("Paused")
        expect(panel).to_contain_text("Billed")
        panel.get_by_role("button", name="Reactivate", exact=True).click()
        panel.get_by_label("Reason").fill("Synthetic agreement renewed")
        panel.get_by_role("button", name="Confirm reactivation").click()
        expect(row).to_contain_text("Active")
        expect(panel.get_by_role("button", name="Pause", exact=True)).to_be_visible()
    finally:
        context.close()


def test_approve_then_end_access(harbour, browser, live_server, h):  # noqa: F811
    grant = ask(h, harbour)
    context = new_context(browser)
    try:
        page = open_desktop(
            context, live_server, "avery.quill", PASSWORD, "access/support"
        )
        expect(page.get_by_text(REASON, exact=True)).to_be_visible()
        expect(page.get_by_role("link", name="Organisations")).to_have_count(0)
        page.get_by_role("button", name="Approve", exact=True).click()
        page.get_by_label("Reason").fill("Verified synthetic issue")
        page.get_by_role("button", name="Confirm approval").click()
        page.get_by_role("button", name="End access", exact=True).click()
        page.get_by_label("Reason").fill("Synthetic issue resolved")
        page.get_by_role("button", name="Confirm end of access").click()
        expect(page.get_by_text("ended", exact=True)).to_be_visible()
        grants = h.get("operator", f"{PATH}/{harbour}/support")["grants"]
        assert [(row["id"], row["state"]) for row in grants] == [(grant["id"], "ended")]
        page.goto(f"{live_server}/v2/#/console/organisations")
        expect(page.get_by_role("alert")).to_contain_text("You do not have access")
    finally:
        context.close()
