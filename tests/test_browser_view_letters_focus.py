"""The view letters (Y, M, D, T, P, C, L, W) keep the keyboard's place: never the bare document."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401

pytestmark = pytest.mark.browser
FOCUSED = "() => {const a = document.activeElement; return a.id || a.getAttribute('aria-label') || a.textContent.trim();}"


def test_view_letters_never_drop_the_focus(browser, live_server, h):
    w = h.shift(h.workspace('Letters draft', '2026-10-01', '2026-11-01'), start='2026-10-05T08:00:00+02:00',
                end='2026-10-05T12:00:00+02:00')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, f"schedule/week/2026-10-04?edit={w['id']}")
        main = page.locator('#main')
        settled = lambda letter: expect(page.locator('#main[data-loaded-view=schedule]:not(:has([aria-busy=true]))')).to_have_count(1)
        for letter in 'ymdtpclw':
            # From a control of the grid (or the view itself, where the grid holds none).
            inside = page.locator('#schedule-view').locator('button:visible, [tabindex="0"]:visible')
            (inside.first if inside.count() else main).focus()
            before = page.evaluate(FOCUSED)
            page.locator('#main .planner-main').evaluate('n => n.dataset.before = "1"')
            page.keyboard.press(letter)
            expect(page.locator('#main .planner-main[data-before]')).to_have_count(0, timeout=20000)
            settled(letter)
            expect(page.locator(':focus'), f'{letter} from {before}').to_have_count(1)  # the body never matches
        # A toolbar control that every view has keeps the focus itself.
        settings = page.locator('.planner-toolbar').get_by_role('button', name=re.compile(r'^View settings\b'))
        settings.focus()
        page.keyboard.press('m')
        expect(page.locator('#schedule-view')).to_be_visible()
        expect(settings).to_be_focused()
    finally:
        context.close()


def test_view_letters_keep_the_focus_in_the_new_look(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    selected = page.locator('.wb-bar [role=tab][aria-selected=true]')
    try:
        # The Weekly wall is a week too, so its letter changes the layout and not the page.
        for start, letter, name in (('Weekly wall', 'w', 'Week'), ('Week', 'm', 'Month'), ('Week', 'd', 'Day')):
            page.goto(f"{live_server}/#schedule/week/2026-10-14?edit={d['id']}&look=new")
            expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule')
            expect(page.locator('#schedule-view .loading')).to_have_count(0)
            page.locator('.wb-bar').get_by_role('tab', name=start, exact=True).click()
            expect(selected).to_have_text(re.compile(f'^{start}'))
            expect(page.locator('#schedule-view .loading')).to_have_count(0)
            page.locator('#schedule-view').locator('button:visible, [tabindex="0"]:visible').first.focus()
            page.keyboard.press(letter)
            expect(selected).to_have_text(re.compile(f'^{name}'))
            expect(page.locator('#schedule-view .loading')).to_have_count(0)
            expect(page.locator(':focus'), f'{letter} from {start}').to_have_count(1)
    finally:
        context.close()
