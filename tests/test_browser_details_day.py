"""A day in the details panel (details_records.ts): who wished for something on it, and what was changed on it."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in, open_rota  # noqa: F401
from .test_browser_details_panel import nothing_cut, open_details

pytestmark = pytest.mark.browser
DAY = '2026-10-05'


def test_a_day_lists_its_wishes_and_its_changes(browser, live_server, h):
    h.command('staff', 'wish.create', {'person_id': h.seed['people'][0], 'kind': 'prefer_off', 'first_day': DAY, 'last_day': DAY, 'points': 2})
    w = h.workspace('Details panel check')
    w = h.shift(w, start=f'{DAY}T08:00:00+02:00', end=f'{DAY}T12:00:00+02:00', people=h.seed['people'][1:2])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1500, 'height': 900})
    try:
        open_rota(page, w['id'])
        expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
        page.evaluate("([id, day]) => location.hash = `schedule/week/${day}?edit=${id}`", [w['id'], DAY])
        panel = open_details(page, 'day:' + DAY)
        panel.get_by_role('tab', name=re.compile('^Wishes')).click()
        expect(panel.locator('.det-person')).to_have_count(1)
        expect(panel.locator('.det-person')).to_contain_text('(2 pts)')
        nothing_cut(panel)
        panel.get_by_role('tab', name='Changes', exact=True).click()
        expect(panel.locator('.history-list > li')).to_have_count(1)
        expect(panel.locator('.history-list')).to_contain_text('Session created')
        nothing_cut(panel)
        panel.locator('.history-list .det-chip').click()
        expect(page.locator('.wk-panel')).to_be_visible()
    finally:
        context.close()
