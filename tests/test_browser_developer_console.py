"""Desktop Developer Console smoke coverage and lazy-route evidence."""
import re

import pytest
from playwright.sync_api import expect

from .governance_support import developer
from .test_browser import browser, live_server, navigate, sign_in

pytestmark = pytest.mark.browser


def test_developer_console_is_a_desktop_lazy_route(browser, live_server, h):
    context, page = sign_in(browser, live_server, developer(h), {"width": 1440, "height": 1000})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        navigate(page, "console/developer", alert=True)
        expect(page.locator("#main")).to_have_attribute("data-loaded-view", "console")
        expect(page.get_by_role("heading", name="Developer resources", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="API keys and service tokens", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="OAuth2 clients", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="Outbound webhooks", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="Webhook delivery log", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="API and agent call explorer", exact=True)).to_be_visible()
        expect(page.get_by_role("link", name="OpenAPI", exact=True)).to_have_attribute("href", "/api/v1/openapi.json")
        unavailable = page.locator("#main .read-unavailable")
        expect(unavailable.first).to_be_visible()
        expect(unavailable.first.get_by_role("button", name=re.compile("Retry"))).to_be_visible()
        assert errors == []
    finally:
        context.close()
