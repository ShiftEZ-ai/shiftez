"""What staff read on the Schedule of a published duty's places: the numbers it was published with, in every view and both
looks, and in words (choosing somebody for a place is the planners')."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, reads_settled, sign_in  # noqa: F401
from .test_browser_schedule import at, show
from .test_published_staffing import approval_ends, duty_for

pytestmark = pytest.mark.browser
VIEWS = ('week', 'people', 'month', 'day', 'coverage', 'list', 'timeline')
# Every word and accessible name of the view, in its order.
SAID = """() => { const host = document.querySelector('#schedule-view');
  return [host.innerText, ...[...host.querySelectorAll('[aria-label]')].map(n => n.getAttribute('aria-label'))]; }"""
MARK = '#schedule-view :is(.pchip.gap, .wl-gap):not(.lg-mark)'


@pytest.mark.timeout(300)
@pytest.mark.parametrize('look', ['today', 'new'])
def test_staff_read_the_published_places_in_every_view(browser, live_server, h, look):
    own, peer = h.seed['people'][:2]
    rota = h.shift(h.workspace('Synthetic duties'), *at(5), people=[own, peer], typ=duty_for(h, 2))['workspace']  # full
    rota = h.shift(rota, *at(6), people=[own, peer], typ=duty_for(h, 3))['workspace']                             # one place open
    h.publish(h.lifecycle(rota, 'validate')['workspace'])
    def read():
        """Every view in turn, from a fresh sign-in: a view is drawn as the ones before it were left."""
        context, page = sign_in(browser, live_server, 'staff', {'width': 1440, 'height': 900})
        said = {}
        for view in VIEWS:
            for day in ('05', '06') if view == 'day' else ('05',):
                show(page, f'schedule/{view}/2026-10-{day}?look={look}')
                reads_settled(page)
                said[view + day] = page.evaluate(SAID)
        return context, page, said

    context, page, first = read()
    context.close()
    approval_ends(h, peer, '2026-10-05')
    context, page, again = read()
    try:
        assert {view: said for view, said in again.items() if said != first[view]} == {}
        # The one open place is there to read, and nothing to press.
        show(page, f'schedule/week/2026-10-05?look={look}')
        expect(page.locator(MARK)).to_have_count(1)
        assert page.locator(MARK).evaluate('n => n.tagName') == 'SPAN'
        expect(page.locator('.app-footer').get_by_text('At publication', exact=True)).to_be_visible()
        show(page, f'schedule/day/2026-10-06?look={look}')
        assert not page.locator('#schedule-view').get_by_role('button', name='choose who').count()
        assert set(page.locator(MARK).evaluate_all('l => l.map(n => n.tagName)')) <= {'SPAN'}
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:  # the coordinator's week has the live figure: a place open on both duties, and something to press
        show(page, f'schedule/week/2026-10-05?look={look}')
        expect(page.locator(MARK)).to_have_count(2, timeout=20_000)
        assert set(page.locator(MARK).evaluate_all('l => l.map(n => n.tagName)')) == {'BUTTON'}
    finally:
        context.close()
