"""The day numbers of Year, and those beside the new Day by the hour, follow an edit and its Undo without a reload: in the
look the Schedule opens in, and in the earlier one."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def test_the_week_beside_a_day_and_the_year_follow_an_edit_and_its_undo(browser, live_server, h):
    from .test_browser_schedule import october, show, watch
    _, d = october(h)  # Alex on 14 Oct, nobody on 15 Oct
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900}, todays_look=False)
    errors = watch(page)
    try:
        # Named as well, so that `show` waits for the new look's own tabs; it is the default without it too.
        route = f"schedule/%s/2026-10-%s?edit={d['id']}&look=new"
        filled, empty = re.compile('1 session, 1 of 1 places filled'), re.compile('1 session, 0 of 1 places filled, 1 to fix')
        beside = page.locator('.wl-week .wl-dh[data-day="2026-10-14"]')
        year, panel = page.locator('.wl-yc[data-day="2026-10-14"]'), page.locator('.dock-panel')
        # Both are read once before the edit; the day never waits for the numbers beside it.
        held = []
        page.route('**/api/schedule/days?*', lambda r: held.append(r))
        show(page, route % ('day', '15'))
        expect(page.locator('.wl-hours-body [data-session]').first).to_be_visible()
        expect(beside).not_to_have_attribute('aria-label', re.compile('session'))
        for r in held:
            r.continue_()
        page.unroute('**/api/schedule/days?*')
        expect(beside).to_have_attribute('aria-label', filled)
        show(page, route % ('year', '14'))
        expect(year).not_to_have_attribute('aria-label', re.compile(r'\d to fix'))
        show(page, route % ('week', '14'))
        page.locator('.wk-grid button.pchip.draggable').first.click(button='right')
        page.get_by_role('menuitem', name=re.compile('^Remove')).click()
        expect(page.locator('.wk-grid button.pchip.draggable')).to_have_count(0)
        show(page, route % ('day', '15'))
        expect(beside).to_have_attribute('aria-label', empty)
        show(page, route % ('year', '14'))
        expect(year).to_have_attribute('aria-label', re.compile('1 to fix'))
        # The open day of Year is drawn again with it.
        year.click()
        expect(panel).to_contain_text('1 open place')
        page.locator('.planner-bar').get_by_role('button', name=re.compile('^Undo last edit')).click()
        expect(year).not_to_have_attribute('aria-label', re.compile(r'\d to fix'))
        expect(panel).to_be_visible()
        expect(panel).not_to_contain_text('open place')
        show(page, route % ('day', '15'))
        expect(beside).to_have_attribute('aria-label', filled)
        expect(panel).to_have_count(0)
        assert not errors, errors
    finally:
        context.close()


def test_the_earlier_looks_year_follows_an_edit_and_its_undo(browser, live_server, h):
    from .test_browser_schedule import october, settled, show, watch
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900}, todays_look=True)
    errors = watch(page)
    try:
        day = page.get_by_role('region', name='Year view').get_by_role('button', name=re.compile('^14 Oct 2026'))
        chip = page.locator('.wk-grid button.pchip.draggable')

        def view(key):
            page.locator('#main').focus()
            page.keyboard.press(key)
            settled(page)
        show(page, f"schedule/year/2026-10-14?edit={d['id']}")
        expect(page.locator('.wb-bar')).to_have_count(0)
        before = day.get_attribute('aria-label')
        view('w')
        chip.first.click(button='right')
        page.get_by_role('menuitem', name=re.compile('^Remove')).click()
        expect(chip).to_have_count(0)
        view('y')
        expect(day).not_to_have_attribute('aria-label', before)
        edited = day.get_attribute('aria-label')
        page.locator('.planner-bar').get_by_role('button', name=re.compile('^Undo last edit')).click()
        expect(day).not_to_have_attribute('aria-label', edited)
        assert not errors, errors
    finally:
        context.close()
