"""Desktop Developer Console smoke coverage and lazy-route evidence."""
import pytest
from playwright.sync_api import expect

from .governance_support import developer
from .test_browser import browser, live_server, sign_in

pytestmark = pytest.mark.browser


def test_developer_console_is_a_desktop_lazy_route(browser, live_server, h):
    context, page = sign_in(browser, live_server, developer(h), {"width": 1440, "height": 1000}, route="console/developer")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        expect(page.locator("#main")).to_have_attribute("data-loaded-view", "console")
        expect(page.get_by_role("heading", name="Developer resources", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="API keys and service tokens", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="OAuth2 clients", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="Outbound webhooks", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="Webhook delivery log", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="API and agent call explorer", exact=True)).to_be_visible()
        expect(page.get_by_role("link", name="OpenAPI", exact=True)).to_have_attribute("href", "/api/v1/openapi.json")
        assert errors == []
    finally:
        context.close()
