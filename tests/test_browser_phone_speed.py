"""What a phone waits for before it shows a duty: the order of the reads, counted, never timed."""
import re

import pytest
from playwright.sync_api import expect

from apps.api.db import transaction

from .test_browser import browser, live_server, navigate, reads_settled, sign_in, wait_held  # noqa: F401
from .test_browser_operator_role_coverage import unread_item
from .test_browser_published_changes import published
from .test_published_operational import absence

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


def test_a_duty_with_approved_leave_never_shows_without_it(browser, live_server, h):
    """The one duty that waits for the leave read: it is not drawn before the read answers, then says the leave at once."""
    workspace = h.workspace('Published with leave')
    workspace = h.shift(workspace, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00',
                        people=h.seed['people'][:2])['workspace']
    h.publish(workspace)
    absence(h, 'leave', '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
    context, page = sign_in(browser, live_server, 'staff', viewport=PHONE)
    try:
        leave = []
        page.route(re.compile(r'/api/availability\?'), lambda route: leave.append(route))
        page.evaluate("""() => {window.bare = 0; new MutationObserver(() => {
          for (const n of document.querySelectorAll('.ag-item.mine'))
            if (!n.querySelector('.ag-leave')?.textContent.includes('Leave approved')) window.bare++;
        }).observe(document.body, {subtree: true, childList: true});
          location.hash = '#schedule/week/2026-10-05';}""")
        wait_held(page, leave)
        reads_settled(page, leave)
        expect(page.locator('.ag-item.mine')).to_have_count(0)
        for route in leave:
            route.continue_()
        expect(page.locator('.ag-item.mine .ag-leave')).to_have_text('Leave approved')
        assert page.evaluate('window.bare') == 0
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


def test_marking_a_notice_read_in_the_inbox_reads_and_draws_nothing_else(browser, live_server, h):
    """Mark as read sends its command and nothing more: the reply says what the card, the counts and the bell now show.
    The other cards stay, the focus goes to the next one, and the last unread notice still leads to the whole list."""
    with transaction(h.app.state.engine, write=True) as db:
        for title in ('First speed item', 'Second speed item'):
            unread_item(db, h, h.seed['identities']['staff'], title)
    unread = h.get('staff', '/api/notifications')['unread_total']
    context, page = sign_in(browser, live_server, 'staff', viewport=PHONE)
    try:
        navigate(page, 'inbox')
        first = page.get_by_role('button', name='Mark as read: First speed item', exact=True)
        expect(first).to_be_visible()
        expect(page.locator('.topbar .bell')).to_have_attribute('aria-label', f'Inbox · {unread} unread')
        reads_settled(page)
        page.evaluate("document.querySelector('#main').dataset.kept = '1'")
        sent = []
        page.on('request', lambda r: sent.append(r.url) if '/api/' in r.url and '/api/pulse' not in r.url else None)
        first.click()
        expect(page.get_by_text('First speed item', exact=True)).to_have_count(0)
        expect(page.locator('.topbar .bell')).to_have_attribute('aria-label', f'Inbox · {unread - 1} unread')
        expect(page.locator('#main[data-kept] .note-main').first).to_be_focused()
        assert [url.split('/api/')[1] for url in sent] == ['commands']
        for _ in range(unread - 1):
            left = page.locator('#main .note-ack').count()
            page.locator('#main .note-ack').first.click()
            expect(page.locator('#main .note-ack')).to_have_count(left - 1)
        expect(page.get_by_text('First speed item', exact=True)).to_be_visible()  # nothing unread: the whole list
    finally:
        context.close()


def test_the_inbox_measures_its_messages_without_writing_what_they_already_say(browser, live_server, h):
    """Whether a message is cut is read for every notification; "More" is written only on one that is, never on the rest:
    each write made the browser style the page again."""
    with transaction(h.app.state.engine, write=True) as db:
        for number in range(12):
            unread_item(db, h, h.seed['identities']['staff'], f'Speed item {number}')
    context, page = sign_in(browser, live_server, 'staff', viewport=PHONE)
    try:
        page.evaluate("""() => {window.writes = 0; new MutationObserver(all => {
          window.writes += all.filter(r => r.target.classList.contains('note-more')).length;
        }).observe(document.body, {subtree: true, attributes: true, attributeFilter: ['hidden']});}""")
        navigate(page, 'inbox')
        expect(page.locator('#main .note-item')).not_to_have_count(0)
        assert page.locator('#main .note-item').count() >= 12
        reads_settled(page)
        assert page.evaluate('window.writes') == 0
    finally:
        context.close()


def test_a_long_agenda_draws_only_the_sessions_near_the_screen(browser, live_server, h):
    """A phone styles and lays out the sessions near its screen; one far below is drawn once it is scrolled to, and holds
    its place until then."""
    day, _ = published(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=PHONE)
    try:
        page.evaluate("day => {location.hash = '#schedule/week/' + day;}", day.isoformat())
        expect(page.locator('#schedule-view .ag-item').first).to_be_visible()
        page.evaluate("""() => {const list = document.querySelector('#schedule-view .ag-list'), one = list.firstElementChild;
          list.append(...Array.from({length: 200}, () => one.cloneNode(true)));}""")
        drawn = """() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(
          [...document.querySelectorAll('#schedule-view .ag-item')].filter(n => n.checkVisibility({contentVisibilityAuto: true})).length))))"""
        assert 0 < page.evaluate(drawn) < 60
        last = page.locator('#schedule-view .ag-list').first.locator('.ag-item').last
        assert last.evaluate('n => n.parentElement.getBoundingClientRect().height') >= 40
        last.scroll_into_view_if_needed()
        page.wait_for_function("n => n.checkVisibility({contentVisibilityAuto: true})", arg=last.element_handle())
        assert page.evaluate(drawn) < 60
    finally:
        context.close()
