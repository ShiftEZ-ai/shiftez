"""The public status page remains readable without an authenticated app session."""

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server  # noqa: F401

pytestmark = pytest.mark.browser


def test_public_status_page_loads_external_assets_without_sign_in(browser, live_server):
    page = browser.new_page()
    try:
        page.goto(live_server + "/status")
        expect(page.get_by_role("heading", name="Service status")).to_be_visible()
        expect(page.get_by_text("Checking current service health…")).to_have_count(0)
        expect(page.locator("#summary")).not_to_contain_text("Checking current service health", timeout=10000)
        assert page.locator("style").count() == 0
        assert page.locator("script[src$='/status.js']").count() == 1
    finally:
        page.close()
