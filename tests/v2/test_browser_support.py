"""Support stays visible across v2 routes. Leaving keeps the approval."""
import pytest
from playwright.sync_api import expect

from tests.conftest import TEST_PASSWORD
from tests.test_accounts import PASSWORD, sign_in
from tests.test_browser import new_context
from tests.test_browser_accounts import users_file  # noqa: F401
from tests.test_browser_support_access import harbour  # noqa: F401
from tests.test_platform_organisations import PATH
from tests.test_support_access import OURS, ask, decide

pytest_plugins = ("tests.test_browser",)
pytestmark = pytest.mark.browser


@pytest.mark.parametrize("width", [1440, 390], ids=["desktop", "phone"])
def test_v2_leave_support_keeps_approval(harbour, h, browser, live_server, width):  # noqa: F811
    grant = ask(h, harbour)
    admin, status = sign_in(h, "avery.quill", PASSWORD)
    assert status == 200
    approved = decide(admin, grant)
    context = new_context(browser, {"width": width, "height": 844})
    try:
        api = context.request
        login = api.post(f"{live_server}/auth/login", headers={"origin": live_server},
                         data={"username": "operator", "password": TEST_PASSWORD})
        assert login.ok
        csrf = next(c["value"] for c in context.cookies() if c["name"] == "rota_csrf")
        opened = api.post(f"{live_server}{PATH}/{harbour}/support/{grant['id']}/open",
                          headers={"origin": live_server, "x-csrf-token": csrf})
        assert opened.ok
        page = context.new_page()
        with page.expect_response(f"{live_server}/api/me") as current:
            page.goto(f"{live_server}/v2/#/home", wait_until="domcontentloaded")
        scoped = current.value.json()
        assert scoped["organisation"]["id"] == harbour
        assert scoped["department"]["name"] == approved["department"]
        expiry = scoped["support"]["expires_at"]
        local = page.evaluate(
            """([value, timeZone]) => new Intl.DateTimeFormat(undefined, {
                dateStyle: 'medium', timeStyle: 'short', timeZone
            }).format(new Date(value))""",
            [expiry, scoped["organisation"]["timezone"]],
        )
        bar = page.get_by_role("region", name="Support access", exact=True)
        expect(bar).to_have_count(1)
        expect(bar).to_contain_text("Read only")
        expect(bar).to_contain_text(scoped["organisation"]["name"])
        expect(bar).to_contain_text(scoped["department"]["name"])
        expect(bar.locator("time")).to_have_attribute("datetime", expiry)
        expect(bar.locator("time")).to_contain_text(local)
        expect(page.get_by_role("heading", name="Home", exact=True)).to_be_visible()
        if width == 390:
            page.get_by_role("button", name="Open navigation").click()
        nav = page.get_by_role("navigation")
        nav.get_by_role("link", name="Inbox", exact=True).click()
        expect(page.get_by_role("heading", name="Inbox", exact=True)).to_be_visible()
        expect(bar).to_have_count(1)
        expect(bar).to_contain_text(scoped["department"]["name"])
        assert bar.evaluate("el => el.scrollWidth <= el.clientWidth")
        leave = bar.get_by_role("button", name="Leave", exact=True)
        expect(leave).to_be_in_viewport()
        if width == 390:
            assert leave.bounding_box()["height"] >= 44

        writes = []
        page.on("request", lambda req: req.method == "POST" and writes.append(req.url))
        with (
            page.expect_response(f"{live_server}/api/me") as refreshed,
            page.expect_response(f"{live_server}{OURS}/leave") as left,
        ):
            leave.press("Enter")
        assert left.value.ok
        home = refreshed.value.json()
        assert home["support"] is None
        assert home["organisation"]["id"] == h.seed["organisation_id"]
        assert home["department"]["id"] == h.seed["department_id"]
        expect(page.get_by_role("heading", name="Home", exact=True)).to_be_visible()
        expect(bar).to_have_count(0)
        expect(page.locator("body")).not_to_contain_text(scoped["department"]["name"])
        assert writes == [f"{live_server}{OURS}/leave"]
        standing = admin.get(OURS).json()["grants"][0]
        assert (standing["id"], standing["state"], standing["expires_at"]) == (
            grant["id"], "active", approved["expires_at"])
    finally:
        context.close()
