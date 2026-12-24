"""Whole-history Operations queries through real controls and the API, including late answers and retry authority."""
import json
import re
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import expect

from .governance_support import developer
from .test_browser import route_fetch, browser, live_server, sign_in, navigate, filter_by, toolbar, close_popover, save_dialog, wait_held, wait_until, pause_clock, reads_settled, reconnect  # noqa: F401
from .test_operations_history_query import history

pytestmark = pytest.mark.browser


def search_for(page, text):
    box = page.get_by_role('searchbox', name='Search events', exact=True)
    box.fill(text)
    box.press('Enter')


def caption(page, text):
    """'Showing a–b of n': the footer counts a single page; several server pages show their range in the shared pager."""
    first, last, total = map(int, re.match(r'Showing (\d+)–(\d+) of (\d+)', text).groups())
    if total > 100:
        expect(page.locator('#main .dt-pager').last).to_contain_text(f'{first}–{last} of {total}')
    else:
        expect(page.locator('.app-footer .page-status .dt-count').last).to_have_text(f'{total} event' + ('' if total == 1 else 's'))
        expect(page.locator('#main .dt-pager').last).to_be_empty()


def clear_filters(page):
    toolbar(page, 'Filter').get_by_role('button', name='Clear all filters', exact=True).click()
    close_popover(page)


@pytest.mark.parametrize('role,width,dark', [('developer', 1440, False), ('operator', 390, True), ('auditor', 1440, True)])
def test_operations_queries_find_old_events_and_preserve_role_actions(browser, live_server, h, role, width, dark):
    role = developer(h) if role == 'developer' else role  # the owner: Admin plus Developer
    ids = history(h)
    context, page = sign_in(browser, live_server, role, viewport={'width': width, 'height': 1000})
    try:
        page.emulate_media(color_scheme='dark' if dark else 'light')
        navigate(page, 'system/operations')
        caption(page, 'Showing 1–100 of 107')
        expect(page.get_by_text('Older Beta delivery error', exact=True)).to_have_count(0)
        # This kind is absent from page one but must still be selectable in the common Filter picker.
        filter_by(page, 'Event', ['publication_notice'])
        caption(page, 'Showing 1–1 of 1')
        expect(page.get_by_text(r'Older Alpha 100%_match\path', exact=True)).to_be_visible()
        clear_filters(page)
        caption(page, 'Showing 1–100 of 107')
        filter_by(page, 'State', ['failed', 'retry'])
        caption(page, 'Showing 1–2 of 2')
        expect(page.get_by_text('Older Beta delivery error', exact=True)).to_be_visible()
        search_for(page, 'no matching error')
        caption(page, 'Showing 0–0 of 0')
        expect(page.get_by_role('heading', name='No matching events', exact=True)).to_be_visible()
        search_for(page, 'Older Alpha')
        caption(page, 'Showing 1–1 of 1')
        if role == 'auditor':
            expect(page.get_by_role('button', name='Retry', exact=True)).to_have_count(0)
            h.command(role, 'outbox.retry', {'reason': 'Reader cannot retry'}, ids['failed'], 1, status=403)
        else:
            page.get_by_role('button', name='Retry', exact=True).click()
            dialog = page.get_by_role('dialog', name='Retry notification event', exact=True)
            dialog.get_by_label('Reason', exact=True).fill('Retry the older filtered event')
            save_dialog(dialog, 'Confirm')
            caption(page, 'Showing 0–0 of 0')
            saved = h.get(role, '/api/operations?q=Older%20Alpha')['outbox']
            assert len(saved) == 1 and saved[0]['id'] == ids['failed']
            assert saved[0]['state'] == 'queued' and saved[0]['revision'] == 2
        search_for(page, '')
        clear_filters(page)
        caption(page, 'Showing 1–100 of 107')
        page.get_by_role('button', name='Next events', exact=True).click()
        caption(page, 'Showing 101–107 of 107')
        # Search resets the server offset rather than searching only the visible older page.
        search_for(page, 'Completed event 50')
        caption(page, 'Showing 1–1 of 1')
        expect(page.get_by_text('Completed event 50', exact=True)).to_be_visible()
        expect(page.get_by_role('button', name='Next events', exact=True)).to_be_hidden()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    finally:
        context.close()


def test_operations_newer_query_owns_rows_and_failed_query_can_retry(browser, live_server, h):
    history(h)
    context, page = sign_in(browser, live_server, 'operator')
    held = []
    try:
        navigate(page, 'system/operations')
        caption(page, 'Showing 1–100 of 107')
        # The retry event keeps the worker pulse active. Only the searches and explicit Retry should read here.
        pause_clock(page)

        def events_query(text):
            def matches(url):
                parsed = urlparse(url)
                return parsed.path == '/api/operations' and parse_qs(parsed.query).get('q') == [text]
            return matches

        def delay_alpha(route):
            held.append((route, route_fetch(route)))

        page.route(events_query('Older Alpha'), delay_alpha, times=1)
        search_for(page, 'Older Alpha')
        wait_held(page, held)
        search_for(page, 'Older Beta')
        caption(page, 'Showing 1–1 of 1')
        expect(page.get_by_text('Older Beta delivery error', exact=True)).to_be_visible()
        route, response = held.pop()
        with page.expect_request_finished(lambda request: request == route.request):
            route.fulfill(response=response)
        page.clock.run_for(16)  # the frame after the held request finishes
        expect(page.get_by_text('Older Beta delivery error', exact=True)).to_be_visible()
        expect(page.get_by_text(r'Older Alpha 100%_match\path', exact=True)).to_have_count(0)

        failed_query = events_query('no matching error')
        page.route(failed_query, lambda route: route.abort(), times=1)
        search_for(page, 'no matching error')
        expect(page.get_by_role('alert')).to_contain_text('Couldn’t load events.')
        expect(page.get_by_text('Older Beta delivery error', exact=True)).to_be_visible()
        with page.expect_response(lambda response: failed_query(response.url) and response.ok):
            page.get_by_role('button', name='Retry loading events', exact=True).click()
        caption(page, 'Showing 0–0 of 0')
        expect(page.get_by_role('alert')).to_have_count(0)
        expect(page.get_by_role('heading', name='No matching events', exact=True)).to_be_visible()
        search_for(page, '')
        caption(page, 'Showing 1–100 of 107')
    finally:
        for route, response in held:
            route.fulfill(response=response)
        context.close()


def test_a_live_update_read_while_a_filter_opens_does_not_redraw_it_away(browser, live_server, h):
    """Operations follows the worker every pulse while it has work. A filter opened while that pulse's refresh was
    still reading stays open: the redraw waits until it is closed (maintenance: the popover was pulled from under the test)."""
    history(h)
    context, page = sign_in(browser, live_server, developer(h))  # Admin + Developer: reads Operations and the requests badge
    try:
        navigate(page, 'system/operations')
        caption(page, 'Showing 1–100 of 107')
        held = []
        page.route('**/api/me', lambda route: held.append(route) if not held else route.continue_())
        wait_held(page, held)  # the pulse's refresh has started reading
        panel = toolbar(page, 'Filter')
        node = panel.element_handle()
        reads = []
        page.on('request', lambda request: reads.append(request.url) if '/api/operations?' in request.url else None)
        # Its read finishes with the filter open; a redraw would read the page while the nav badges it reloads come in.
        with page.expect_response(lambda response: '/api/requests/all?' in response.url):
            held[0].continue_()
        page.evaluate('() => new Promise(done => requestAnimationFrame(done))')
        assert reads == [] and node.evaluate('n => n.isConnected'), 'the page was redrawn under the open filter'
        expect(panel).to_be_visible()
        # Closed, the waiting update is drawn.
        with page.expect_request(lambda request: '/api/operations?' in request.url):
            close_popover(page)
    finally:
        context.close()


def test_panels_show_answers_that_arrive_before_the_page_does(browser, live_server, h):
    """A loading placeholder that showed stays 400 ms, with the page behind it: the panels' answers may come meanwhile."""
    context, page = sign_in(browser, live_server, 'operator')
    try:
        first, answered = [], set()
        page.route(re.compile(r'/api/operations\?'), lambda route: first.append(route))
        page.on('requestfinished', lambda request: answered.add(urlparse(request.url).path))
        pause_clock(page)
        page.evaluate("location.hash = 'system/operations'")
        wait_held(page, first)
        page.clock.run_for(350)
        expect(page.locator('#main .loading:not(.sk-wait)')).to_be_visible()
        first[0].continue_()
        early = {'/api/system/monitor-events', '/api/system/status-files', '/api/system/auth-summary', '/api/agent-calls'}
        wait_until(page, lambda: early <= answered, lambda: f'unanswered: {early - answered}')
        expect(page.get_by_role('heading', name='External monitor incidents', exact=True)).to_have_count(0)
        page.clock.resume()
        for text in ('No external monitor incidents recorded.', 'No host status files configured.', 'No agent calls recorded.',
                     'Daily totals (UTC)'):
            expect(page.get_by_text(text, exact=True)).to_be_visible()
        expect(page.locator('#main .loading')).to_have_count(0)
    finally:
        context.close()


# The panels that fill themselves: heading, the words while it reads, and the words once the (empty) answer is in.
PANELS = {
    '/api/system/monitor-events': ('External monitor incidents', 'Loading external monitor incidents…', 'No external monitor incidents recorded.'),
    '/api/system/status-files': ('Host status & alerts', 'Loading host status files…', 'No host status files configured.'),
    '/api/system/auth-summary': ('Sign-in security summary', 'Loading sign-in security summary…', 'Daily totals (UTC)'),
    '/api/agent-calls': ('Recent agent calls', 'Loading recent agent calls…', 'No agent calls recorded.'),
}
# Everything put in a live region from now on, also what is cleared or replaced again.
RECORD_SAID = """() => {window.said=[];
  const region='[aria-live],[role=status],[role=alert]',keep=n=>{const text=n.textContent.trim();if(text)said.push(text);};
  new MutationObserver(records=>{for(const r of records){const near=r.target.nodeType===1?r.target:r.target.parentElement;
    const live=near?.closest(region);if(live)keep(live);
    for(const n of r.addedNodes)if(n.nodeType===1){if(n.matches(region))keep(n);n.querySelectorAll(region).forEach(keep);}}})
    .observe(document.body,{subtree:true,childList:true,characterData:true});}"""


@pytest.mark.parametrize('answer', ['failure', 'success'])
def test_a_panel_replaced_by_a_refresh_ignores_its_late_answer(browser, live_server, h, answer):
    """A refresh replaces each panel while its read is on its way: the late answer changes nothing and is never said to a
    screen reader, for the fresh panel already shows its own."""
    context, page = sign_in(browser, live_server, 'operator')
    held, holding = [], [True]

    def panel(path):
        heading = page.get_by_role('heading', name=PANELS[path][0], exact=True)
        return page.locator('#main section.panel').filter(has=heading)

    def read(route):
        if holding[0]:
            held.append(route)
        else:
            route.continue_()

    try:
        page.route(lambda url: urlparse(url).path in PANELS, read)
        navigate(page, 'system/operations')
        wait_held(page, held, count=len(PANELS))
        assert {urlparse(route.request.url).path for route in held} == set(PANELS)
        replaced = {}
        for path, (_, loading, _) in PANELS.items():
            expect(panel(path)).to_contain_text(loading)
            replaced[path] = panel(path).element_handle()
        before = {path: node.text_content() for path, node in replaced.items()}

        holding[0] = False
        reconnect(page)  # the refresh: every panel is drawn anew and reads again
        for path, (_, _, fresh) in PANELS.items():
            expect(panel(path)).to_contain_text(fresh)
            assert not replaced[path].evaluate('node => node.isConnected')
        reads_settled(page, held)
        page.evaluate(RECORD_SAID)

        while held:
            route = held.pop()
            if answer == 'success':
                route.continue_()
            else:  # a busy reply: the calm failure, which is said in the page's live region wherever its note is
                route.fulfill(status=503, content_type='application/json', body=json.dumps({'error': {
                    'code': 'COMMAND_WRITE_TIMEOUT', 'message': 'The system is busy, so this change was not saved. Try again.'}}))
        reads_settled(page)
        said = page.evaluate('said')
        assert not [text for text in said if 'Couldn’t load' in text], said
        assert {path: node.text_content() for path, node in replaced.items()} == before
        for path, (_, _, fresh) in PANELS.items():
            expect(panel(path)).to_contain_text(fresh)
        expect(page.locator('#main .read-failed')).to_have_count(0)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
