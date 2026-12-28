"""What staff read on the Schedule of a published duty's places: the numbers it was published with, in every view and both
looks, and in words (choosing somebody for a place is the planners')."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, reads_settled, sign_in, wait_held  # noqa: F401
from .test_browser_schedule import at, show
from .test_published_staffing import absent, approval_ends, duty_for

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
    absent(h, peer, '2026-10-05T00:00:00+02:00', '2026-10-05T23:00:00+02:00')
    absent(h, peer, '2026-10-06T09:00:00+02:00', '2026-10-06T10:00:00+02:00')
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


@pytest.mark.parametrize('places', [2, 3])
def test_the_footer_of_a_staff_agenda_is_the_same_however_fast_the_staffing_is(browser, live_server, h, places):
    """The staffing comes after the week is drawn, or is there before it (the way back from another week). Its answer adds
    nothing to the footer of a covered week. `At publication`
    stands in the footer where the agenda shows an open place, and not in a week whose every duty is covered."""
    own, peer = h.seed['people'][:2]
    rota = h.shift(h.workspace('Synthetic duties', end='2026-10-18'), *at(5), people=[own, peer], typ=duty_for(h, 2))['workspace']
    rota = h.shift(rota, *at(12), people=[own, peer], typ=duty_for(h, places))['workspace']
    h.publish(h.lifecycle(rota, 'validate')['workspace'])
    context, page = sign_in(browser, live_server, 'staff', {'width': 390, 'height': 844})
    try:
        foot, agenda, staffing = page.locator('.app-footer'), page.locator('#schedule-view .ag'), '**/api/publications/*/coverage'
        week, held = 'schedule/week/2026-10-{}'.format, []

        def footer(day):
            expect(agenda.locator('.ag-open:not(.lg-mark)')).to_have_count(open_places[day])
            reads_settled(page, held)
            return foot.evaluate("n => [n.textContent, ...[...n.querySelectorAll('button')].map(b => b.ariaLabel)]")
        open_places = {'05': 0, '12': places - 2}
        for day, other in (('05', '12'), ('12', '05')):
            page.route(staffing, lambda route: held.append(route))
            page.goto('about:blank')
            page.goto(f'{live_server}/#{week(day)}')
            wait_held(page, held)
            expect(agenda.locator('.ag-list li')).to_have_count(1)
            reads_settled(page, held)  # the staffing comes last: any other answer after it would draw the page again
            before = None if open_places[day] else footer(day)
            while held:
                held.pop().continue_()
            page.unroute(staffing)
            late = footer(day)  # as it was drawn: opened again, the page would draw it with the staffing it has by then
            assert before in (None, late), day  # an answer without an open place changes no button of the footer
            show(page, week(other))
            footer(other)
            show(page, week(day))
            assert footer(day) == late, day
            assert late[0].count('At publication') == open_places[day], late
    finally:
        context.close()
