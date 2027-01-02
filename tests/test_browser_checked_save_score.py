"""An edit and its live update must show the same score as a fresh read."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, reads_settled, sign_in  # noqa: F401
from .test_checked_save_score import two_sessions
from .test_home import identity


@pytest.mark.browser
@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_the_footer_says_the_score_of_a_save_checked_at_once(browser, live_server, h):
    """On the page that saved and on a colleague's, which draws the save from its live update: what a reload says."""
    _, rota = two_sessions(h)
    identity(h, 'second', ['coordinator', 'approver'])
    whole, desks = [], [sign_in(browser, live_server, role, viewport={'width': 1700, 'height': 1000},
                                route=f"schedule/week/2026-10-04?edit={rota['id']}") for role in ('coordinator', 'second')]
    (_, mine), (_, theirs) = desks
    theirs.on('request', lambda r: whole.append(r.url) if f"/api/workspaces/{rota['id']}?view=schedule" in r.url else None)

    def score(page):
        return page.locator('.app-footer .score-pill')

    def why(page):
        score(page).click()
        panel = page.get_by_role('dialog', name='Why this score')
        expect(panel).to_contain_text('Lost points below add up to')
        said = panel.inner_text()
        page.keyboard.press('Escape')
        return said

    def staffed(count):
        for _, page in desks:
            expect(page.locator('#schedule-view button.pchip.draggable')).to_have_count(count, timeout=30_000)
            reads_settled(page)

    def saves(page, act, left):
        with page.expect_response(lambda r: r.url.endswith('/api/commands')) as reply:
            act()
        assert reply.value.ok, reply.value.text()
        staffed(left)

    def remove(page):
        page.locator('#schedule-view button.pchip.draggable').first.click(button='right')
        page.get_by_role('menuitem', name=re.compile('^Remove')).click()

    try:
        staffed(2)
        for page in (mine, theirs):  # the first save of a page just opened reads the draft behind its window
            saves(page, lambda page=page: remove(page), 1)
            saves(page, lambda page=page: page.locator('.planner-bar').get_by_role('button', name=re.compile('^Undo')).first.click(), 2)
        whole.clear()
        saves(mine, lambda: remove(mine), 1)
        said = [(score(page).get_attribute('aria-label'), why(page)) for _, page in desks]
        if h.app.state.engine.dialect.name == 'sqlite':  # (PostgreSQL's notice holds 8000 bytes: a longer save is read whole)
            assert whole == [], 'the live update was not drawn as it came'
        for (_, page), (label, reasons) in zip(desks, said, strict=True):
            page.reload()
            expect(score(page)).to_have_attribute('aria-label', label, timeout=30_000)
            assert why(page) == reasons
    finally:
        for context, _ in desks:
            context.close()
