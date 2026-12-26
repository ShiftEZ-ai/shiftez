"""What a phone waits for before it shows a duty: the order of the reads, counted, never timed."""
import re

import pytest
from playwright.sync_api import expect

from apps.api.db import transaction

from .test_browser import browser, live_server, navigate, reads_settled, route_fetch, sign_in, wait_held  # noqa: F401
from .test_browser_operator_role_coverage import unread_item
from .test_browser_published_changes import published
from .test_published_operational import absence

pytestmark = pytest.mark.browser
PHONE = {'width': 390, 'height': 844}


def count_draws(page):
    page.evaluate("""() => {window.draws = 0; const measure = performance.measure;
      performance.measure = (name, o) => {if (name.startsWith('render:schedule')) window.draws++; return measure.call(performance, name, o);};}""")


def answer(page, held, live):
    """The live check answers once the days are on screen: one that comes sooner is part of the first draw."""
    wait_held(page, held)
    page.wait_for_function('() => window.draws === 1')
    live(held.pop())


def test_duties_are_read_beside_the_saved_views_and_drawn_before_the_leave_read(browser, live_server, h):
    """The published days are asked for while the saved views are still on their way, once; a duty without approved leave
    is on screen while the leave read is still on its way, and nothing is drawn again when that answers."""
    day, _ = published(h)
    context, page = sign_in(browser, live_server, 'staff', viewport=PHONE)
    try:
        views, leave, sessions = [], [], []
        page.route(re.compile(r'/api/table-views\?'), lambda route: views.append(route))
        page.route(re.compile(r'/api/availability\?'), lambda route: leave.append(route))
        reads_settled(page)  # Home reads the day of the next duty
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
        count_draws(page)
        draws = 'window.draws'
        held = []
        page.route(re.compile(r'/api/publications/[^/]+/coverage'), lambda route: held.append(route))
        page.evaluate("day => {location.hash = '#schedule/week/' + day;}", day.isoformat())
        answer(page, held, lambda route: route.continue_())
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


# What a reader sees and hears of the Schedule; numbered ids and the key's own numbers differ between any two draws.
SHOWN = """() => {
  const read = root => {const copy = root.cloneNode(true);
    for (const n of [copy, ...copy.querySelectorAll('*')]) for (const a of [...n.attributes])
      if (/^(id|for|list|name|aria-(labelledby|describedby|controls|owns)|data-((lg|rk|focus).*|placing-scroll))$/.test(a.name)) n.removeAttribute(a.name);
    for (const n of [copy, ...copy.querySelectorAll('*')]) for (const a of [...n.attributes].sort((x, y) => x.name < y.name ? -1 : 1)) {
      n.removeAttribute(a.name); n.setAttributeNode(a);}
    copy.querySelectorAll('[style=""]').forEach(n => n.removeAttribute('style'));
    copy.querySelectorAll('.fade-in').forEach(n => n.classList.remove('fade-in'));  // how it came in, not what it shows
    return copy.outerHTML.replace(/></g, '>\\n<').split('\\n');};
  return [...read(document.querySelector('#main')), ...[...document.querySelectorAll('.app-footer')].flatMap(read)];}"""


def with_problems(body, check):
    """The same rule break, unknown eligibility and coverage gap in the stored check and in the live one."""
    first, second = check['coverage'][:2]
    where = {key: first[key] for key in ('shift_id', 'start', 'end')}
    person = next(p['person_id'] for s in body['shifts'] if s['id'] == first['shift_id'] for p in s['participants'])
    finding = {'person_id': person, 'severity': 'error', 'rule_id': None, 'rule_version': None,
               'remediation_type': 'schedule', 'outside_rota': False, **where}
    check['findings'] += [
        {**finding, 'code': 'MAX_DUTIES', 'message': 'Synthetic: more duties than the rule allows', 'detail': {}, 'finding_key': 'a' * 64},
        {**finding, 'code': 'ELIGIBILITY_MISSING', 'message': 'Synthetic: eligibility is not known',
         'detail': {'evidence_state': 'unknown'}, 'finding_key': 'b' * 64},
        {**finding, 'code': 'COVERAGE_GAP', 'message': 'Synthetic: a place is open', 'person_id': None,
         'shift_id': second['shift_id'], 'start': second['start'], 'end': second['end'], 'detail': {}, 'finding_key': 'c' * 64}]
    second.update(status='gap', scheduled=0, available_eligible=0, required=1, places_needed=1, places_filled=0, places_open=1)


@pytest.mark.parametrize('width', [390, 1440])
@pytest.mark.parametrize('problems', [False, True], ids=['covered', 'problems'])
def test_the_schedule_shows_the_same_with_and_without_the_draw_an_equal_check_skips(browser, live_server, h, width, problems):
    """An equal live check is not drawn. Drawn all the same (a key no view reads makes it unequal), every element, word
    and mark is the one already shown, also in an opened session: rule breaks, unknown eligibility and a gap included."""
    day, _ = published(h)
    seen = {}
    for drawn in (False, True):
        context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': width, 'height': 900})
        windows, held = {}, []
        try:
            def stored(route):
                reply = route_fetch(route)
                body = reply.json()
                if body['coverage']:
                    windows['body'] = body
                    if problems:
                        with_problems(body, body)
                route.fulfill(response=reply, json=body)

            def live(route):
                reply = route_fetch(route)
                body = reply.json()
                if problems:
                    with_problems(windows['body'], body['evaluation'])
                if drawn:
                    body['evaluation']['coverage'][0]['synthetic_unread_key'] = 1
                route.fulfill(response=reply, json=body)

            page.route(re.compile(r'/api/schedule/sessions\?'), stored)
            page.route(re.compile(r'/api/publications/[^/]+/coverage'), lambda route: held.append(route))
            count_draws(page)
            page.evaluate("day => {location.hash = '#schedule/week/' + day;}", day.isoformat())
            answer(page, held, live)
            if drawn:
                page.wait_for_function('() => window.draws >= 2')
            expect(page.locator('#schedule-view[data-live-checked]')).to_be_visible()
            reads_settled(page)
            assert page.evaluate('window.draws') == 1 + drawn
            page.wait_for_function('() => !document.getAnimations().some(a => a.playState === "running" && a.effect.getTiming().iterations !== Infinity)')
            shown = page.evaluate(SHOWN)
            session = page.locator('#schedule-view .ag-item, #schedule-view .pchip').first
            session.click()
            panel = page.locator('.side-panel:not([hidden]) .st-summary')
            expect(panel).to_be_visible()
            seen[drawn] = shown, panel.inner_text()
            if problems:
                words = '\n'.join(shown)
                assert all(said in words for said in ('more duties than the rule allows', 'This person is not eligible for this clinic'))
                assert re.search(r'class="(ag-open|[^"]*pchip gap)', words), 'the open place is on screen'
        finally:
            page.unroute_all(behavior='ignoreErrors')
            context.close()
    (without, session), (with_it, same_session) = seen[False], seen[True]
    assert [pair for pair in zip(without, with_it) if pair[0] != pair[1]] == [] and len(without) == len(with_it)
    assert session == same_session


def test_a_staff_agenda_draws_a_live_check_that_has_news(browser, live_server, h):
    """A staff member's agenda has no stored check to compare with: only a live check with every duty covered and nothing
    found is left undrawn, and a later draw with it shows the same. A gap or a finding is always drawn."""
    day, _ = published(h)
    for news in (None, 'gap', 'not_staffed', 'finding'):
        context, page = sign_in(browser, live_server, 'staff', viewport=PHONE)
        held = []
        try:
            def live(route):
                reply = route_fetch(route)
                body = reply.json()
                check = body['evaluation']
                if news == 'finding':
                    check['findings'].append({'code': 'MAX_DUTIES', 'message': 'Synthetic', 'severity': 'error', 'detail': {},
                                              'person_id': None, 'finding_key': 'a' * 64, 'shift_id': check['coverage'][0]['shift_id']})
                elif news:
                    check['coverage'][0].update(status=news)
                route.fulfill(response=reply, json=body)

            page.route(re.compile(r'/api/publications/[^/]+/coverage'), lambda route: held.append(route))
            count_draws(page)
            page.evaluate("day => {location.hash = '#schedule/week/' + day;}", day.isoformat())
            answer(page, held, live)
            if news:
                page.wait_for_function('() => window.draws >= 2')
            view = page.locator('#schedule-view[data-live-checked]')
            expect(view.locator('.ag-item').first).to_be_visible()
            reads_settled(page)
            assert page.evaluate('window.draws') == (2 if news else 1), news
            if not news:
                agenda = "() => [...document.querySelectorAll('#schedule-view .ag-day')].map(n => n.innerText)"
                before = page.evaluate(agenda)
                page.get_by_role('button', name='Next week', exact=True).click()
                page.wait_for_function('() => window.draws >= 2')
                page.get_by_role('button', name='Previous week', exact=True).click()
                page.wait_for_function('() => window.draws >= 3')
                expect(view.locator('.ag-item').first).to_be_visible()
                assert page.evaluate(agenda) == before
        finally:
            page.unroute_all(behavior='ignoreErrors')
            context.close()


def test_a_rota_without_a_stored_check_draws_the_live_one(browser, live_server, h):
    """Nothing known at publication is not the same as nothing wrong: the live check is drawn, also when it finds nothing."""
    day, _ = published(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=PHONE)
    held = []
    try:
        def unchecked(route):
            reply = route_fetch(route)
            body = reply.json()
            for source in body['sources']:
                source['checked'] = False
            route.fulfill(response=reply, json={**body, 'coverage': [], 'findings': []})

        def clean(route):
            reply = route_fetch(route)
            body = reply.json()
            body['evaluation']['findings'] = []
            route.fulfill(response=reply, json=body)

        page.route(re.compile(r'/api/schedule/sessions\?'), unchecked)
        page.route(re.compile(r'/api/publications/[^/]+/coverage'), lambda route: held.append(route))
        count_draws(page)
        page.evaluate("day => {location.hash = '#schedule/week/' + day;}", day.isoformat())
        answer(page, held, clean)
        page.wait_for_function('() => window.draws === 2')
        expect(page.locator('#schedule-view[data-live-checked]')).to_be_visible()
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
