"""The new Schedule's other layouts (`?look=new`): Month, Day, Year and Coverage on real rotas, and two drafts compared."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def test_each_layout_draws_the_rota_and_opens_what_is_pressed(browser, live_server, h):
    from .test_browser_schedule import october, show, watch
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    try:
        edit = f"?edit={d['id']}&look=new"
        show(page, 'schedule/month/2026-10-14' + edit)
        expect(page.locator('.wl-month .wl-day').first).to_be_visible()
        show(page, 'schedule/coverage/2026-10-14' + edit)
        expect(page.locator('#schedule-view .wl-host table')).to_be_visible()
        # Its day columns are equal until one is dragged or sized by keyboard; that width stays for the weekday.
        days = page.locator('.wl-cover thead th:has(.wl-dh)')
        widths = days.evaluate_all('l => l.map(x => Math.round(x.getBoundingClientRect().width))')
        assert max(widths) - min(widths) <= 1, widths
        days.nth(1).locator('.dt-resize').press('ArrowRight')
        show(page, 'schedule/coverage/2026-10-14' + edit)
        expect(days.nth(1)).to_have_attribute('style', re.compile(r'--dt-w: \d+px'))
        show(page, 'schedule/year/2026-10-14' + edit)
        expect(page.locator('#schedule-view .wl-host')).to_contain_text('October')
        show(page, 'schedule/day/2026-10-14' + edit)
        session = page.locator('.wl-session[data-session]').first
        expect(session).to_be_visible()
        session.locator('button').first.click()
        expect(page.locator('.wk-panel, .dock').first).to_be_visible()
        # A day opens its details beside the month; a day of the year says its rotas and opens in the week.
        show(page, 'schedule/month/2026-10-14' + edit)
        page.locator('.wl-day-head[data-day="2026-10-14"]').click()
        expect(page.get_by_role('button', name='Open the day', exact=True)).to_be_visible()
        show(page, 'schedule/year/2026-10-14' + edit)
        page.locator('.wl-yc[data-day="2026-10-14"]').click()
        page.get_by_role('button', name='Open the week', exact=True).click()
        expect(page.locator('#schedule-view .wk-grid')).to_be_visible()
        # The List adds how full each session is and how long it lasts.
        show(page, 'schedule/list/2026-10-14' + edit)
        for name in ('Filled', 'Hours'):
            expect(page.locator('#schedule-view').get_by_role('columnheader', name=name)).to_be_visible()
        # The old look still draws today's own views.
        show(page, f"schedule/month/2026-10-14?edit={d['id']}&look=today")
        expect(page.locator('.wl-host')).to_have_count(0)
        assert not errors, errors
    finally:
        context.close()


def test_two_drafts_are_drawn_beside_and_over_each_other(browser, live_server, h):
    from .test_browser_schedule import _october_with_overlap, show, watch
    _, d, d2 = _october_with_overlap(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    try:
        show(page, f"schedule/week/2026-10-15?edit={d['id']}&mode=side&compare={d2['id']}&look=new")
        two = page.locator('.wl-compare')
        expect(two.locator('.wk-grid')).to_have_count(2)
        # Today's picker, scores and list of differences stay below.
        expect(page.locator('#schedule-view').get_by_label('Compare with', exact=True)).to_have_value(d2['id'])
        expect(page.locator('#schedule-view').get_by_role('heading', name='Sessions', exact=True)).to_be_visible()
        two.get_by_role('radio', name='Overlay', exact=True).click()
        expect(two.locator('.wk-grid')).to_have_count(1)
        two.get_by_role('switch', name='Only what differs').uncheck()
        expect(two.locator('.wk-grid')).to_have_count(1)
        two.get_by_role('button', name='Close comparison').click()
        expect(two).to_have_count(0)
        expect(page.locator('#schedule-view .wk-grid')).to_be_visible()
        assert not errors, errors
    finally:
        context.close()


def test_a_supervision_team_starts_with_its_supervisor(browser, live_server, h):
    from .test_browser_schedule import show
    from .test_browser_schedule_cards import paired
    w = paired(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/people/2026-10-04?edit={w['id']}&look=new")
        page.get_by_role('button', name=re.compile('^Saved views')).click()
        page.get_by_text('Supervision and trainees', exact=True).click()
        team = page.locator('.person-group:has(+ .pg-under)').first
        expect(team).to_have_attribute('data-row-person', h.seed['people'][1])
        expect(page.locator('.pg-under').first).to_have_attribute('data-row-person', h.seed['people'][0])
    finally:
        context.close()
