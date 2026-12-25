"""The new Schedule (`?look=new`): today's Week grid in its new headings. It stays off until asked for, keeps every
control of the grid, and names a closed group's sessions that have a problem."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def test_new_look_is_asked_for_kept_and_left(browser, live_server, h):
    from .test_browser_schedule import october, show
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        route = f"schedule/week/2026-10-14?edit={d['id']}"
        dressed = page.locator('#schedule-view.wb-schedule .wk-grid')
        show(page, route)
        expect(page.locator('#schedule-view .wk-grid')).to_be_visible()
        expect(dressed).to_have_count(0)
        expect(page.locator('.wg-tile')).to_have_count(0)
        show(page, route + '&look=new')
        expect(dressed).to_be_visible()
        # It is kept in this browser, and every control of today's grid is on it.
        page.reload()
        expect(dressed).to_be_visible()
        expect(dressed.locator('.wk-rowhead .wg-tile').first).to_be_visible()
        expect(dressed.locator('button.pchip[data-assignment]').first).to_be_visible()
        expect(dressed.locator('input.wk-check').first).to_be_attached()
        show(page, route + '&look=today')
        expect(page.locator('#schedule-view .wk-grid')).to_be_visible()
        expect(dressed).to_have_count(0)
    finally:
        context.close()


def test_closed_group_names_the_session_to_fix_and_opens_it(browser, live_server, h):
    from .test_browser_schedule import october, show
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        grid = page.locator('#schedule-view.wb-schedule .wk-grid')
        gap = grid.locator('.pchip.gap').first
        expect(gap).to_be_visible()
        shift = gap.get_attribute('data-shift')
        for toggle in grid.locator('.wk-toggle[aria-expanded=true]').all():
            toggle.click()
        expect(gap).to_have_count(0)
        named = grid.locator(f'.wg-bad[data-shift="{shift}"]')
        expect(named).to_be_visible()
        expect(named).to_have_accessible_name(re.compile('to fix'))
        named.click()
        expect(page.locator('.wk-panel')).to_be_visible()
    finally:
        context.close()
