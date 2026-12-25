"""The view letters (Y, M, D, T, P, C, L, W) keep the keyboard's place: never the bare document."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401

pytestmark = pytest.mark.browser
FOCUSED = "() => {const a = document.activeElement; return a === document.body ? 'body' : a.id || a.getAttribute('aria-label') || a.textContent.trim();}"


def test_view_letters_never_drop_the_focus(browser, live_server, h):
    w = h.shift(h.workspace('Letters draft', '2026-10-01', '2026-11-01'), start='2026-10-05T08:00:00+02:00',
                end='2026-10-05T12:00:00+02:00')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, f"schedule/week/2026-10-04?edit={w['id']}")
        main = page.locator('#main')
        settled = lambda letter: expect(page.locator('#main[data-loaded-view=schedule]:not(:has([aria-busy=true]))')).to_have_count(1)
        lost = []
        for letter in 'ymdtpclw':
            # From a control of the grid (or the view itself, where the grid holds none).
            inside = page.locator('#schedule-view').locator('button:visible, [tabindex="0"]:visible')
            (inside.first if inside.count() else main).focus()
            before = page.evaluate(FOCUSED)
            page.locator('#main .planner-main').evaluate('n => n.dataset.before = "1"')
            page.keyboard.press(letter)
            expect(page.locator('#main .planner-main[data-before]')).to_have_count(0, timeout=20000)
            settled(letter)
            page.wait_for_timeout(200)
            if page.evaluate(FOCUSED) == 'body':
                lost.append((letter, before))
        assert not lost, lost
        # A toolbar control that every view has keeps the focus itself.
        settings = page.locator('.planner-toolbar').get_by_role('button', name=re.compile(r'^View settings\b'))
        settings.focus()
        page.keyboard.press('m')
        expect(page.locator('#schedule-view')).to_be_visible()
        expect(settings).to_be_focused()
    finally:
        context.close()
