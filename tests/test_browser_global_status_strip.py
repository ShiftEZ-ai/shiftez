"""The shell renders one deduplicated status strip for organisation state and support access."""
import pytest
from playwright.sync_api import expect

from .test_browser import expect_loaded, sign_in

pytestmark = pytest.mark.browser


def test_global_status_strip_combines_support_and_paused_state(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin')
    try:
        def add_state(route):
            response = route.fetch()
            body = response.json()
            body['support'] = {'expires_at': '2026-12-30T12:00:00Z'}
            body['organisation'] = {**body['organisation'], 'paused_at': '2026-12-29T12:00:00Z'}
            route.fulfill(response=response, json=body)
        page.route('**/api/me*', add_state)
        page.goto(live_server + '/#home')
        page.reload()
        expect_loaded(page, 'home')
        strip = page.locator('.global-status-strip')
        expect(strip).to_be_visible()
        expect(strip).to_contain_text('Support access')
        expect(strip).to_contain_text('Organisation paused')
        expect(page.locator('[role="region"][aria-label="Organisation status"]')).to_have_count(1)
        expect(strip.get_by_role('link', name='Review')).to_have_count(1)
        expect(strip.get_by_role('link', name='Review')).to_have_attribute('href', '#configuration/plan-and-billing')
    finally:
        context.close()
