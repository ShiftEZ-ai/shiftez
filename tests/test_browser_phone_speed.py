"""What a phone waits for before it shows a duty: the order of the reads, counted, never timed."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in, wait_held  # noqa: F401
from .test_browser_published_changes import published

pytestmark = pytest.mark.browser
PHONE = {'width': 390, 'height': 844}


def test_duties_are_read_beside_the_saved_views_and_drawn_before_the_leave_read(browser, live_server, h):
    """The published days are asked for while the saved views are still on their way, once; a duty without approved leave
    is on screen while the leave read is still on its way, and nothing is drawn again when that answers."""
    day, _ = published(h)
    context, page = sign_in(browser, live_server, 'staff', viewport=PHONE)
    try:
        views, leave, sessions = [], [], []
        page.route(re.compile(r'/api/table-views\?'), lambda route: views.append(route))
        page.route(re.compile(r'/api/availability\?'), lambda route: leave.append(route))
        page.on('request', lambda r: sessions.append(r.url) if '/api/schedule/sessions?' in r.url else None)
        page.evaluate("day => {location.hash = '#schedule/week/' + day;}", day.isoformat())
        wait_held(page, views)
        wait_held(page, sessions)
        duty = page.locator('#schedule-view .ag-item.mine')
        expect(duty).to_have_count(0)
        for route in views:
            route.continue_()
        page.unroute(re.compile(r'/api/table-views\?'))
        expect(duty).to_have_count(1)
        expect(page.locator('#schedule-view[data-live-checked]')).to_be_visible()
        wait_held(page, leave)
        assert len(sessions) == 1, sessions
        duty.evaluate('node => {node.dataset.kept = "1";}')
        with page.expect_response(re.compile(r'/api/availability\?')):
            for route in leave:
                route.continue_()
        page.evaluate('() => new Promise(done => requestAnimationFrame(() => setTimeout(done)))')
        expect(page.locator('#schedule-view .ag-item.mine[data-kept]')).to_have_count(1)
        expect(page.locator('#schedule-view .ag-leave')).to_have_count(0)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.parametrize('role', ['staff', 'coordinator'])
def test_a_live_check_that_changes_nothing_draws_nothing_again(browser, live_server, h, role):
    """The published days are drawn once: not a second time for a live check that only repeats what they show, on the
    first week opened and on the next one."""
    day, _ = published(h)
    context, page = sign_in(browser, live_server, role, viewport=PHONE)
    try:
        page.evaluate("""() => {window.draws = 0; const measure = performance.measure;
          performance.measure = (name, o) => {if (name.startsWith('render:schedule')) window.draws++; return measure.call(performance, name, o);};}""")
        draws = 'window.draws'
        with page.expect_response(re.compile(r'/api/publications/[^/]+/coverage')):
            page.evaluate("day => {location.hash = '#schedule/week/' + day;}", day.isoformat())
        view = page.locator('#schedule-view[data-live-checked]')
        expect(view.locator('.ag-item').first).to_be_visible()
        assert page.evaluate(draws) == 1
        page.get_by_role('button', name='Next week', exact=True).click()
        page.wait_for_function('() => window.draws >= 2')
        expect(view).to_be_visible()
        assert page.evaluate(draws) == 2
    finally:
        context.close()
