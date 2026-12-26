"""The new Schedule keeps a keyboard user's place: whatever draws the grid again gives the focus back to the same thing (a
folded group, the handle of a width, a day), its focus ring is never cut, and a year already read outlives a failed refresh and is not green on an old check."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, pick_view, reconnect, sign_in  # noqa: F401
from .test_browser_fe_c4 import DESKTOP, my_duties
from .test_browser_new_schedule_layouts import show_new
from .test_browser_published_refresh import FAILURES, settle

pytestmark = pytest.mark.browser


def rota(h):
    w = h.shift(h.workspace('Kept place'), people=h.seed['people'][:2])['workspace']
    return h.lifecycle(w, 'validate')['workspace']


def test_a_group_folded_with_the_keyboard_keeps_the_focus(browser, live_server, h):
    w = rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP, todays_look=False)
    try:
        show_new(page, f"schedule/week/2026-10-04?edit={w['id']}")
        pick_view(page, 'People')
        head = page.locator('.people-grid .wk-toggle').first
        name = head.locator('strong').inner_text()
        again = page.locator('.people-grid .wk-toggle').filter(has_text=name).first
        head.focus()
        for key, is_open in (('Enter', 'false'), ('Space', 'true')):
            page.keyboard.press(key)
            expect(again).to_have_attribute('aria-expanded', is_open)
            expect(again).to_be_focused()
    finally:
        context.close()


def test_the_handle_of_a_width_keeps_the_focus_when_the_grid_is_drawn_again(browser, live_server, h):
    w = rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP, todays_look=False)
    try:
        show_new(page, f"schedule/week/2026-10-04?edit={w['id']}")
        handle = page.locator('#schedule-view .wk-corner [role=separator]').first
        handle.focus()
        page.keyboard.press('ArrowRight')
        width = int(handle.get_attribute('aria-valuenow'))
        before = page.locator('#schedule-view .wk-grid').element_handle()
        h.shift(h.detail(w)['workspace'], people=[], role='admin')
        # A colleague's change draws the grid again; saved outside the running server, it is told at the stream's next look (20 s).
        page.wait_for_function('n => !n.isConnected', arg=before, timeout=45_000)
        expect(handle).to_be_focused()
        page.keyboard.press('ArrowRight')
        expect(handle).not_to_have_attribute('aria-valuenow', str(width))
        assert int(handle.get_attribute('aria-valuenow')) > width
    finally:
        context.close()


@pytest.mark.parametrize('width', [1024, 1440])
def test_the_rings_of_the_days_beside_a_day_are_drawn_inside_their_box(browser, live_server, h, width):
    w = rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': width, 'height': 900}, todays_look=False)
    try:
        show_new(page, f"schedule/day/2026-10-04?edit={w['id']}")
        page.keyboard.press('Shift')  # keyboard modality: a focused control draws its ring
        for place in ('.wl-week>.wl-dh', '.wl-hours-scroll'):
            ring = page.locator(place).first.evaluate("n => {n.focus();const s=getComputedStyle(n);return [document.activeElement===n, parseFloat(s.outlineOffset)+parseFloat(s.outlineWidth)];}")
            assert not ring[0] or ring[1] <= 0, (place, ring)
    finally:
        context.close()


def test_a_year_already_read_stays_when_its_refresh_fails(browser, live_server, h):
    _, days, _ = my_duties(h)
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP, todays_look=False)
    banner = page.locator('#main > .stale-banner')
    try:
        show_new(page, f'schedule/year/{days[1]}?edit=none')
        settle(page)
        shown, reads = page.locator('#schedule-view .sd-host'), re.compile(r'/api/schedule/(days|calendar|sessions)')
        before = shown.inner_text()
        page.route(reads, FAILURES['no_answer'])
        reconnect(page)
        settle(page)
        expect(banner).to_have_count(1)
        assert before and shown.inner_text() == before
        page.unroute(reads)
        page.clock.run_for(61_000)
        settle(page)
        expect(banner).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('todays', [False, True], ids=['new_look', 'todays_look'])
def test_no_day_of_the_year_is_green_once_a_rule_changed_since_the_check(browser, live_server, h, todays):
    w = h.lifecycle(h.shift(h.workspace('Year of a check'), people=h.seed['people'][:1])['workspace'], 'validate')['workspace']  # nothing to fix or improve
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP, todays_look=todays)
    day = page.locator('#schedule-view').get_by_role('button', name=re.compile(r'\b4 Oct 2026\b')).first
    old, asks, fine = re.compile('from the last check'), page.locator('.app-footer .health-pill').filter(has_text='Needs a check'), page.locator('#schedule-view .wl-yc.ok')
    try:
        (navigate if todays else show_new)(page, f"schedule/year/2026-10-04?edit={w['id']}")
        expect(day).to_be_visible(timeout=30_000)
        expect(day).not_to_have_accessible_name(old)
        expect(asks).to_have_count(0)
        expect(fine).to_have_count(0 if todays else 1)
        h.policy({'kind': 'max_duties', 'maximum': 90, 'window': 'week'}, severity='advisory')
        page.reload()
        expect(asks).to_have_count(1, timeout=30_000)
        expect(day).to_have_accessible_name(old)
        expect(fine).to_have_count(0)
    finally:
        context.close()
