"""The new Schedule's other layouts (`?look=new`): Month, Day, Year and Coverage on real rotas, and two drafts compared."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def show_new(page, route):
    """Opens the new Schedule at a route and waits for that render: its tabs stand where today's toolbar does."""
    from .test_browser_schedule import settled
    page.evaluate("r => {if (location.hash !== '#' + r) {document.querySelector('#main').removeAttribute('data-loaded-view'); location.hash = r;}}", route)
    settled(page)
    expect(page.locator('.wb-bar').get_by_role('tab').first).to_be_visible(timeout=30000)


def test_each_layout_draws_the_rota_and_opens_what_is_pressed(browser, live_server, h):
    from .test_browser_schedule import october, show, watch
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    try:
        edit = f"?edit={d['id']}&look=new"
        show_new(page, 'schedule/month/2026-10-14' + edit)
        expect(page.locator('.wl-month .wl-day').first).to_be_visible()
        show_new(page, 'schedule/coverage/2026-10-14' + edit)
        expect(page.locator('#schedule-view .wl-host table')).to_be_visible()
        # Its day columns are equal until one is dragged or sized by keyboard; that width stays for the weekday.
        days = page.locator('.wl-cover thead th:has(.wl-dh)')
        widths = days.evaluate_all('l => l.map(x => Math.round(x.getBoundingClientRect().width))')
        assert max(widths) - min(widths) <= 1, widths
        days.nth(1).locator('.dt-resize').press('ArrowRight')
        show_new(page, 'schedule/month/2026-10-14' + edit)
        show_new(page, 'schedule/coverage/2026-10-21' + edit)  # another week: the same weekday
        expect(days.nth(1)).to_have_attribute('style', re.compile(r'--dt-w: \d+px'))
        show_new(page, 'schedule/year/2026-10-14' + edit)
        expect(page.locator('#schedule-view .wl-host')).to_contain_text('October')
        show_new(page, 'schedule/day/2026-10-14' + edit)
        session = page.locator('.wl-session[data-session]').first
        expect(session).to_be_visible()
        session.locator('button').first.click()
        expect(page.locator('.wk-panel, .dock').first).to_be_visible()
        # A day opens its details beside the month; a day of the year says its rotas and opens in the week.
        show_new(page, 'schedule/month/2026-10-14' + edit)
        page.locator('.wl-day-head[data-day="2026-10-14"]').click()
        expect(page.get_by_role('button', name='Open the day', exact=True)).to_be_visible()
        show_new(page, 'schedule/year/2026-10-14' + edit)
        page.locator('.wl-yc[data-day="2026-10-14"]').click()
        page.get_by_role('button', name='Open the week', exact=True).click()
        expect(page.locator('#schedule-view .wk-grid')).to_be_visible()
        # The List adds how full each session is and how long it lasts.
        show_new(page, 'schedule/list/2026-10-14' + edit)
        for name in ('Filled', 'Hours'):
            expect(page.locator('#schedule-view').get_by_role('columnheader', name=name)).to_be_visible()
        # The old look still draws today's own views.
        show(page, f"schedule/month/2026-10-14?edit={d['id']}&look=today")
        expect(page.locator('.wl-host')).to_have_count(0)
        assert not errors, errors
    finally:
        context.close()


def test_two_drafts_are_drawn_beside_and_over_each_other(browser, live_server, h):
    from .test_browser_schedule import _october_with_overlap, watch
    _, d, d2 = _october_with_overlap(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    try:
        show_new(page, f"schedule/week/2026-10-15?edit={d['id']}&mode=side&compare={d2['id']}&look=new")
        two = page.locator('.wl-compare')
        expect(two.locator('.wk-grid')).to_have_count(2)
        # Today's picker, scores and list of differences stay below.
        expect(page.locator('#schedule-view').get_by_label('Compare with', exact=True)).to_have_value(d2['id'])
        expect(page.locator('#schedule-view').get_by_role('heading', name='Sessions', exact=True)).to_be_visible()
        two.get_by_role('radio', name='Overlay', exact=True).click()
        expect(two.locator('.wk-grid')).to_have_count(1)
        expect(two.get_by_role('radio', name='Overlay', exact=True)).to_be_focused()
        two.get_by_role('switch', name='Only what differs').uncheck()
        expect(two.locator('.wk-grid')).to_have_count(1)
        two.get_by_role('button', name='Close comparison').click()
        expect(two).to_have_count(0)
        expect(page.locator('#schedule-view .wk-grid')).to_be_visible()
        assert not errors, errors
    finally:
        context.close()


def test_a_supervision_team_starts_with_its_supervisor(browser, live_server, h):
    from .test_browser_schedule_cards import paired
    w = paired(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show_new(page, f"schedule/people/2026-10-04?edit={w['id']}&look=new")
        page.get_by_role('button', name=re.compile('^All views')).click()
        page.get_by_role('menuitemradio', name='Supervision', exact=True).click()
        team = page.locator('.person-group:has(+ .pg-under)').first
        expect(team).to_have_attribute('data-row-person', h.seed['people'][1])
        expect(page.locator('.pg-under').first).to_have_attribute('data-row-person', h.seed['people'][0])
    finally:
        context.close()


def test_a_month_prints_by_name_or_as_a_calendar_and_a_day_has_one_tab_stop(browser, live_server, h):
    from .test_browser_schedule import _october_with_overlap, watch
    from .test_browser import planner_tool
    _, d, _ = _october_with_overlap(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = watch(page)
    try:
        show_new(page, f"schedule/day/2026-10-15?edit={d['id']}&look=new")
        hours = page.locator('.wl-hours-body')
        expect(hours).to_have_attribute('role', 'grid')
        expect(hours.locator('[tabindex="0"]')).to_have_count(1)
        show_new(page, f"schedule/month/2026-10-15?edit={d['id']}&look=new")
        planner_tool(page, 'Export…')
        sheet = page.locator('.export-dialog .export-page')
        expect(sheet.first).to_be_visible()
        expect(sheet.locator('.sp-month').first).to_be_visible()
        page.get_by_label('Month shows', exact=True).select_option('lines')
        expect(sheet.locator('.wl-month').first).to_be_visible()
        expect(sheet.locator('.sp-month')).to_have_count(0)
        page.get_by_label('Month shows', exact=True).select_option('names')
        expect(sheet.locator('.sp-month').first).to_be_visible()
        assert not errors, errors
    finally:
        context.close()


def test_a_board_card_says_where_its_session_is(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show_new(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        page.get_by_role('button', name='New view').click()
        page.get_by_role('dialog', name='New view').get_by_role('button', name='Board').click()
        expect(page.locator('.wl-board .wl-card .wl-card-place').first).not_to_be_empty()
    finally:
        context.close()
