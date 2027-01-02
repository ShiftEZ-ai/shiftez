"""The sign-in over a kept page, in a real browser: while it stands only the sign-in can be used, at a desk and on a phone.
Each point is noted by itself, so one run says which of them hold."""
import re

import pytest
from playwright.sync_api import expect

from scripts.system_command import LEGACY_PREFIX

from .conftest import TEST_PASSWORD
from .test_browser import browser, fill_sign_in, live_server, navigate, reads_settled, sign_in, wait_until  # noqa: F401
from .test_browser_access_pages import Reader
from .test_browser_requests import new_request
from .test_browser_session import end_sessions, identify_again

pytestmark = pytest.mark.browser
PHONE = {'width': 390, 'height': 844}
TYPED = 'Typed before the session ended'
SHADE = 'dialog.login-resume'
# The window on top is the sign-in, no more than `known` others are open, the focus is in it (or on nothing), and its form
# can be used (a window above it would keep the focus out).
ON_TOP = """known => {
  const shade = document.querySelector('dialog.login-resume'), at = document.elementFromPoint(innerWidth / 2, innerHeight / 2);
  const open = [...document.querySelectorAll('dialog[open]')].filter(d => d !== shade).length;
  const focus = document.activeElement;
  const kept = !focus || focus === document.body || shade?.contains(focus);
  [...shade?.querySelectorAll('input, button') ?? []].find(n => n.checkVisibility() && !n.disabled)?.focus();
  return !!shade?.open && shade.contains(at) && open <= known && kept && shade.contains(document.activeElement); }"""


# Whether these words are on the page or kept for a reload.
HELD = """words => [...document.querySelectorAll('input, textarea')].some(n => n.value.includes(words)) || document.body.innerText.includes(words)
  || JSON.stringify([{...localStorage}, {...sessionStorage}]).includes(words)"""
# Whether these words are shown now: in a field or as text that is not hidden.
SHOWN = """words => [...document.querySelectorAll('body *')].some(n => (n.value?.includes?.(words) || [...n.childNodes].some(c => c.nodeType === 3 && c.data.includes(words)))
  && n.checkVisibility({visibilityProperty: true}))"""
# What is shown beside the sign-in (nothing may be), whatever rule of its own it has.
BESIDE = """() => [...document.querySelectorAll('body > :not(.login-resume), body > :not(.login-resume) *')]
  .filter(n => n.checkVisibility({visibilityProperty: true})).map(n => n.outerHTML.slice(0, 120))"""
# Whether the app itself is shown: not the start-up screen, not the sign-in page.
FRAME = """() => [...document.querySelectorAll('#department-nav, #main:not(.boot, .login-layout)')].some(n => n.checkVisibility({visibilityProperty: true}))"""


def read_out(page):
    """What the browser gives a screen reader."""
    cdp = page.context.new_cdp_session(page)
    try:
        nodes = cdp.send('Accessibility.getFullAXTree')['nodes']
        return ' '.join(str((n.get(part) or {}).get('value') or '') for n in nodes if not n.get('ignored') for part in ('name', 'value'))
    finally:
        cdp.detach()


def typed_form(browser, live_server, viewport=None):
    """Requests, reached from Home, with typed words in an open form."""
    phone = viewport == PHONE
    context, page = sign_in(browser, live_server, 'staff' if phone else 'coordinator', viewport=viewport)
    navigate(page, 'home')
    navigate(page, 'requests')
    words = new_request(page, 'Leave' if phone else 'Record leave').locator('textarea:visible').first
    words.fill(TYPED)
    return context, page, words


def later(page, ms):
    """The page's own clock goes on by `ms`, and what the page asked for then is answered."""
    page.clock.run_for(ms)
    reads_settled(page)


def end(h, page):
    end_sessions(h, page)
    page.evaluate("window.dispatchEvent(new Event('online'))")  # the page reads its state again and finds the session ended
    return page.locator(SHADE)


@pytest.mark.parametrize('viewport', [None, PHONE], ids=['desk', 'phone'])
def test_only_the_sign_in_can_be_used_until_it_is_finished(browser, live_server, h, viewport):
    context, page, words = typed_form(browser, live_server, viewport)
    try:
        shade = end(h, page)
        expect(shade.get_by_role('status')).to_be_visible()
        known = page.evaluate("() => document.querySelectorAll('dialog[open]:not(.login-resume)').length")
        page.evaluate("() => { window.__kept = [...document.querySelectorAll('dialog')]; }")
        shown = lambda: page.locator('#main').get_attribute('data-loaded-view')
        got = {}

        def note(point, act, opened=0):
            view = shown()
            act()
            reads_settled(page)  # a window that would open is there by then
            got[point] = page.evaluate(ON_TOP, known + opened) and shown() == view
            page.evaluate("""() => { for (const d of document.querySelectorAll('dialog')) if (!window.__kept.includes(d)) d.remove();
                const shade = document.querySelector('dialog.login-resume'); if (!shade.open) shade.showModal(); }""")

        keys = page.keyboard
        shade.locator('input:visible, button:visible').first.focus()
        note('Ctrl K', lambda: keys.press('Control+k'))
        note('Ctrl Shift F', lambda: keys.press('Control+Shift+F'))
        note('Alt M', lambda: keys.press('Alt+m'))
        nothing_focused = lambda: page.evaluate("() => document.activeElement?.blur()")
        note('?', lambda: (nothing_focused(), keys.press('?')))
        note('Ctrl K with nothing focused', lambda: (nothing_focused(), keys.press('Control+k')))
        note('Tab', lambda: [keys.press('Tab') for _ in range(25)])
        note('Escape twice', lambda: (keys.press('Escape'), keys.press('Escape'), keys.press('Escape')))
        note('Back', lambda: page.evaluate('() => history.back()'))
        note('Forward', lambda: page.evaluate('() => history.forward()'))
        note('a notification link', lambda: page.evaluate("""type => navigator.serviceWorker?.dispatchEvent(new MessageEvent('message',
            {data: {type, url: location.origin + '/#people'}}))""", LEGACY_PREFIX + '-open'))
        note('a late window', lambda: page.evaluate("""() => { const d = document.createElement('dialog'); d.textContent = 'Late';
            document.body.append(d); d.showModal(); }"""), opened=1)
        got['copy'] = page.evaluate("""() => { const main = document.querySelector('#main'); getSelection().selectAllChildren(main);
            const e = new ClipboardEvent('copy', {bubbles: true, cancelable: true}); main.dispatchEvent(e);
            getSelection().removeAllRanges(); return e.defaultPrevented; }""")
        got['screen reader'] = TYPED not in read_out(page) and 'Main navigation' not in read_out(page)
        # What the page says late (a message, a wait, a toast) waits.
        page.clock.install()
        page.evaluate("""() => Promise.all([importBundle('dom.js'), importBundle('loading.js')]).then(([dom, loading]) => {
            dom.announce('Late one'); dom.announce('Late two', true); loading.say('Late three'); dom.notify('Late four'); })""")
        later(page, 1_000)
        got['nothing beside it'] = page.evaluate(BESIDE) == []
        got['late words'] = 'Late' not in read_out(page) and 'Late' not in shade.inner_text() \
            and not page.evaluate("() => window.find('Late', false, false, true, false, true)")
        page.emulate_media(media='print')
        got['print'] = page.evaluate("() => { const main = document.querySelector('#main'); return getComputedStyle(main).visibility === 'hidden'; }")
        page.emulate_media(media='screen')
        got['tab title'] = page.title().startswith('Sign in')
        assert got == dict.fromkeys(got, True)
        # Signed in again: the form is as it was, and the shortcuts work.
        identify_again(shade, 'staff' if viewport == PHONE else 'coordinator')[1].click()
        expect(shade).to_have_count(0)
        expect(words).to_have_value(TYPED)
        expect(words).to_be_visible()
        # A second time, and the person types on where they were.
        words.press('End')
        expect(end(h, page).get_by_role('status')).to_be_visible()
        identify_again(shade, 'staff' if viewport == PHONE else 'coordinator')[1].click()
        expect(shade).to_have_count(0)
        page.keyboard.type(' and after')
        expect(words).to_have_value(TYPED + ' and after')
    finally:
        context.close()


@pytest.mark.parametrize('form', ['takes ten seconds', 'fails', 'never answers'])
def test_the_page_is_covered_before_the_form_is_there(browser, live_server, h, form):
    context, page, words = typed_form(browser, live_server)
    try:
        page.clock.install()
        asked = []
        page.route('**/auth/config', lambda route: asked.append(route))
        shade = end(h, page)

        def covered(*said):
            for text in said:
                expect(shade).to_contain_text(text)
            page.keyboard.press('Control+k')
            expect(page.locator('dialog.palette')).to_have_count(0)
            expect(words).to_be_hidden()

        covered('your session was ended', 'Opening sign-in')
        wait_until(page, lambda: len(asked) == 1, 'the form was not asked for')
        if form == 'takes ten seconds':
            page.clock.fast_forward(10_000)
            covered('your session was ended', 'Opening sign-in')
        else:
            if form == 'fails':
                asked[0].abort()
            else:
                page.clock.fast_forward(61_000)
            covered('your session was ended', 'Couldn’t load sign-in' if form == 'fails' else 'Didn’t load in')
            shade.get_by_role('button', name='Retry').click()
            wait_until(page, lambda: len(asked) == 2, 'Retry did not ask again')
            covered('your session was ended', 'Opening sign-in')
        asked[-1].continue_()
        expect(shade.get_by_role('status')).to_be_visible()
        identify_again(shade, 'coordinator')[1].click()
        expect(shade).to_have_count(0)
        expect(words).to_have_value(TYPED)
    finally:
        context.close()


def test_the_page_stays_readable_without_a_connection(browser, live_server, h):
    """By intent: only the server's own answer ends the session, never a question that got none."""
    context, page, words = typed_form(browser, live_server)
    try:
        failed = []
        page.route(re.compile('/api/|/auth/'), lambda route: (failed.append(route.request.url), route.abort()))
        page.evaluate("window.dispatchEvent(new Event('online'))")
        wait_until(page, lambda: failed, 'the page asked nothing')
        reads_settled(page)
        expect(page.locator(SHADE)).to_have_count(0)
        expect(words).to_have_value(TYPED)
    finally:
        context.close()


def test_returning_online_checks_the_session_while_a_page_is_reloading(browser, live_server, h):
    """The sign-in does not wait for the page's own reads."""
    context, page = sign_in(browser, live_server, 'coordinator', route='people')
    try:
        reads_settled(page)
        held, asked = [], []
        page.route('**/api/events**', lambda route: route.abort())  # the live stream would tell of the end by itself
        page.route('**/api/catalogues**', lambda route: held.append(route))
        page.evaluate("() => { window.dispatchEvent(new Event('offline')); window.dispatchEvent(new Event('online')); }")
        wait_until(page, lambda: held, 'the page was not read again')
        reads_settled(page, held=held)
        expect(page.locator(SHADE)).to_have_count(0)  # the session holds
        page.on('request', lambda r: asked.append(r.method) if r.url.endswith('/auth/session') else None)
        shade = end(h, page)
        expect(shade).to_be_visible()
        expect(shade).to_contain_text('your session was ended')
        assert asked == ['HEAD']
        for route in held:
            route.abort()
    finally:
        context.close()


def test_an_open_search_closes_and_works_again_afterwards(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        search = page.locator('dialog.palette')
        page.keyboard.press('Control+k')
        expect(search).to_be_visible()
        end_sessions(h, page)
        page.evaluate("window.dispatchEvent(new Event('online'))")
        shade = page.locator(SHADE)
        expect(shade.get_by_role('status')).to_be_visible()
        expect(search).to_have_count(0)
        identify_again(shade, 'coordinator')[1].click()
        expect(shade).to_have_count(0)
        page.keyboard.press('Control+k')
        expect(search).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize('ending', ['another account', 'another account, a form open', 'signed out', 'access ended'])
def test_another_account_starts_afresh(browser, live_server, h, ending):
    words = ending == 'another account, a form open'
    context, page = typed_form(browser, live_server)[:2] if words else sign_in(browser, live_server, 'coordinator')
    try:
        if not words:
            navigate(page, 'people')
            name = h.get('coordinator', '/api/directory')['people'][0]['display_name']
            expect(page.locator('#main').get_by_text(name).first).to_be_visible()
        page.evaluate('() => { window.__first = true; }')
        assert not words or page.evaluate(HELD, TYPED)
        if ending.startswith('another account'):
            end_sessions(h, page)
            page.evaluate("window.dispatchEvent(new Event('online'))")
            shade = page.locator(SHADE)
            expect(shade.get_by_role('status')).to_be_visible()
            if not shade.get_by_label('Username or email', exact=True).is_visible():
                shade.get_by_role('button', name='Use another account', exact=True).click()
            identify_again(shade, 'staff')[1].click()
            page.wait_for_function('() => window.__first === undefined')
            expect(page.get_by_role('button', name=re.compile('^Account menu, '))).to_be_visible(timeout=20000)
            assert not page.evaluate(HELD, TYPED)
            return
        if ending == 'signed out':
            page.get_by_role('button', name=re.compile('^Account menu, ')).click()
            page.get_by_role('menuitem', name='Sign out', exact=True).click()
        else:
            held = []
            page.route('**/auth/config', lambda route: held.append(route))
            page.evaluate("window.dispatchEvent(new CustomEvent('session-expired', {detail: {code: 'ACCESS_REVOKED'}}))")
            wait_until(page, lambda: held, 'the sign-in was not asked for')
            assert name not in page.content()
            held[0].continue_()
        expect(page.get_by_label('Username or email', exact=True).or_(page.get_by_label('Password', exact=True)).first).to_be_visible()
        for step in (lambda: page.keyboard.press('Control+k'), lambda: page.keyboard.press('Control+Shift+F'),
                     lambda: page.evaluate('() => history.back()')):
            step()
            reads_settled(page)
            expect(page.locator('dialog.palette, .fb-dialog')).to_have_count(0)
            assert name not in page.content()
    finally:
        context.close()


REFUSED = {'error': {'code': 'SESSION_EXPIRED', 'message': 'ended'}}


def refuse_reads(page, renew):
    """Every read is refused, from when `renew` has changed the session's key: refused before that, the session has ended."""
    reads, early, changed = re.compile('/api/'), [], []

    def refuse(route):
        route.fulfill(status=401, json=REFUSED)
    page.route(reads, lambda route: refuse(route) if changed else early.append(route))
    renew()
    changed.append(True)
    for route in early:
        refuse(route)
    return reads


def unchecked(page, renew, late=False):
    """Every read is refused and nothing can be asked about the session, whose key `renew` has changed; `again` ends that.
    `late`: the question gets its answer, but only then."""
    asked = []
    page.route('**/auth/session', lambda route: (asked.append(route), late or route.abort()))
    reads = refuse_reads(page, renew)
    page.evaluate("window.dispatchEvent(new Event('online'))")
    wait_until(page, lambda: asked, 'the session was not asked about')
    shade = page.locator(SHADE)
    expect(shade).to_be_visible(timeout=15_000)
    expect(shade).to_contain_text('could not be checked')
    expect(shade.locator('form')).to_be_visible()

    def again():
        page.unroute(reads)
        for route in asked if late else ():
            route.continue_()
        page.unroute('**/auth/session')
    return shade, again


def renewed(page):
    """The same session with a new key."""
    token = next(c['value'] for c in page.context.cookies() if c['name'].endswith('rota_csrf'))
    origin = page.evaluate('location.origin')
    assert page.context.request.post(origin + '/auth/refresh', headers={'origin': origin, 'X-CSRF-Token': token}).ok


@pytest.mark.parametrize(('typing', 'late'), [('', False), ('', True), ('name', False), ('name filled in', False), ('password', False)],
                         ids=['nothing typed', 'a late answer', 'a name typed', 'a name filled in', 'a password being typed'])
def test_a_session_that_holds_after_all_gives_the_page_back(browser, live_server, h, typing, late):
    """By itself, but never under somebody who types: what they type stays in the sign-in, and they go back themselves."""
    context, page, words = typed_form(browser, live_server)
    page.clock.install()
    try:
        words.press('End')
        words.press('ArrowLeft')
        shade, again = unchecked(page, lambda: renewed(page), late)
        expect(words).to_be_hidden()
        if typing.startswith('name'):
            name = shade.get_by_label('Username or email', exact=True)
            expect(name.or_(shade.get_by_role('button', name='Use another account', exact=True)).first).to_be_visible()
            if not name.is_visible():
                shade.get_by_role('button', name='Use another account', exact=True).click()
            if typing == 'name':
                name.click()
                page.keyboard.type('sam')
            else:  # as a password manager does it
                name.evaluate("n => { n.value = 'sam'; n.dispatchEvent(new Event('input', {bubbles: true})); }")
            again()
            expect(shade.get_by_role('button', name=re.compile('^Continue as '))).to_be_visible(timeout=12_000)
            later(page, 6_000)  # longer than it takes to ask again
            expect(name).to_have_value('sam')
            expect(words).to_be_hidden()
            name.fill('')
        elif typing:
            identify_again(shade, 'coordinator')
            password = shade.get_by_label('Password', exact=True)
            password.fill('')
            password.click()
            page.keyboard.type('synthetic-')
            again()
            back = shade.get_by_role('button', name=re.compile('^Continue as '))
            typed = 'synthetic-'
            for _ in range(60):  # a key every 200 ms across the change
                page.keyboard.type('x')
                typed += 'x'
                later(page, 200)
                if back.is_visible():
                    break
            page.keyboard.type('yz')
            expect(password).to_have_value(typed + 'yz')
            expect(words).to_be_hidden()
            back.click()
        else:
            again()
        expect(shade).to_have_count(0, timeout=12_000)
        page.keyboard.type('!')  # the words, the field and the place in it are as they were
        expect(words).to_have_value(TYPED[:-1] + '!' + TYPED[-1])
        expect(words).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize('meanwhile', ['the session ended', 'another account signed in'])
def test_the_way_back_asks_the_server_again(browser, live_server, h, meanwhile):
    """Offered to somebody who began to type while the page was drawn afresh under the sign-in; pressed after a change."""
    context, page = sign_in(browser, live_server, 'coordinator', route='people')
    try:
        shade, again = unchecked(page, lambda: renewed(page))
        name = shade.get_by_label('Username or email', exact=True)
        expect(name.or_(shade.get_by_role('button', name='Use another account', exact=True)).first).to_be_visible()
        if not name.is_visible():
            shade.get_by_role('button', name='Use another account', exact=True).click()
        held = []
        page.route('**/api/catalogues**', lambda route: held.append(route))
        again()
        wait_until(page, lambda: held, 'the page was not drawn afresh')
        name.fill('sam')
        for route in held:
            route.continue_()
        page.unroute('**/api/catalogues**')
        back = shade.get_by_role('button', name=re.compile('^Continue as '))
        expect(back).to_be_visible(timeout=20_000)
        end_sessions(h, page)
        if meanwhile == 'another account signed in':
            assert context.request.post(live_server + '/auth/login', headers={'origin': live_server},
                                        data={'username': 'staff', 'password': TEST_PASSWORD}).ok
        back.click()
        expect(back).to_have_count(0)
        expect(shade).to_contain_text('your session was ended')
        expect(page.locator('#main')).to_be_hidden()
        expect(name).to_have_value('sam')
    finally:
        context.close()


@pytest.mark.parametrize('typed', ['', 'sam'], ids=['nothing typed', 'a name typed'])
def test_another_account_meets_the_sign_in_page(browser, live_server, h, typed):
    """The page asks for its own session, which has ended: it starts afresh."""
    context, page = sign_in(browser, live_server, 'coordinator', route='people')
    try:
        menu = page.get_by_role('button', name=re.compile('^Account menu, '))
        first = menu.get_attribute('aria-label').removeprefix('Account menu, ')
        drawn = h.get('coordinator', '/api/catalogues')['people'][0]['display_name']
        wait_until(page, lambda: page.evaluate(FRAME) and page.evaluate(HELD, drawn), 'the list was not drawn')
        shade, again = unchecked(page, lambda: renewed(page))
        name = shade.get_by_label('Username or email', exact=True)
        expect(name.or_(shade.get_by_role('button', name='Use another account', exact=True)).first).to_be_visible()
        if not name.is_visible():
            shade.get_by_role('button', name='Use another account', exact=True).click()
        account = []
        page.route('**/api/me', lambda route: (account.append(route), len(account) == 1 and route.continue_()))
        again()
        wait_until(page, lambda: len(account) == 2, 'the page was not drawn afresh')
        if typed:
            name.fill(typed)
        assert context.request.post(live_server + '/auth/login', headers={'origin': live_server},
                                    data={'username': 'staff', 'password': TEST_PASSWORD}).ok
        account[1].continue_()
        page.unroute('**/api/me')
        expect(page.locator('#main.login-layout')).to_be_visible(timeout=20_000)
        expect(page.locator('#main')).to_contain_text('your session was ended')
        expect(shade).to_have_count(0)
        page.clock.install()
        for _ in range(24):  # and it stays so
            assert not page.evaluate(FRAME) and not page.evaluate(HELD, drawn)
            later(page, 250)
        fill_sign_in(page, 'staff')
        expect(menu).to_be_visible(timeout=20_000)
        reads_settled(page)
        assert first not in page.evaluate('document.documentElement.outerHTML + JSON.stringify([{...localStorage}, {...sessionStorage}])')
    finally:
        context.close()


@pytest.mark.parametrize(('read', 'wait'), [('catalogues**', 0), ('catalogues**', 5), ('pulse', 0)],
                         ids=['at its lists', 'at its lists, a slow sign-in page', 'later'])
def test_a_session_that_ends_while_the_page_is_drawn_keeps_it_covered(browser, live_server, h, read, wait):
    """The page behind waits, however long the sign-in page takes. The name given meanwhile is there again, no password."""
    context, page = sign_in(browser, live_server, 'coordinator', route='people')
    try:
        assert page.evaluate(FRAME)
        shade, again = unchecked(page, lambda: renewed(page))
        expect(shade.locator('form')).to_be_visible()
        held = []
        page.route('**/api/' + read, lambda route: held.append(route))
        again()
        wait_until(page, lambda: held, 'the page was not drawn afresh')
        reads_settled(page, held=held)  # the lists and the pulse are read together: `later` is once the lists are there
        full, name = read != 'pulse', page.get_by_label('Username or email', exact=True)  # full: the sign-in page takes over
        if full:
            other = shade.get_by_role('button', name='Use another account', exact=True)
            expect(name.or_(other).first).to_be_visible()
            if not name.is_visible():
                other.click()
            name.fill('sam')
            shade.get_by_role('button', name='Continue', exact=True).click()
            shade.get_by_label('Password', exact=True).fill('Typed too')
        end_sessions(h, page)
        page.evaluate('() => { const seen = ' + FRAME + '; window.__seen = 0; const look = () => { if (seen()) window.__seen++; requestAnimationFrame(look); }; look(); }')
        if wait:
            page.evaluate("""ms => { const real = window.fetch;
                window.fetch = async (...a) => { if (String(a[0]).includes('/auth/config')) await new Promise(r => setTimeout(r, ms)); return real(...a); }; }""", wait * 1000)
        for route in held:  # before unroute, which would let them go itself
            route.continue_()
        page.unroute('**/api/' + read)
        expect(page.get_by_text('your session was ended').first).to_be_visible(timeout=20_000)
        expect(page.locator('.login-form form').first).to_be_visible(timeout=20_000)
        reads_settled(page)
        assert page.evaluate('() => window.__seen') == 0
        assert page.locator(SHADE).count() == (not full)  # else the sign-in page itself
        if full:
            expect(name).to_have_value('sam')
            expect(page.locator('#current-password')).to_have_value('')
    finally:
        context.close()


NO_ANSWER = {'busy': lambda route: route.fulfill(status=503), 'no connection': lambda route: route.abort(),
             'another page': lambda route: route.fulfill(status=200, content_type='text/html', body='')}


@pytest.mark.parametrize(('answer', 'session'), [('busy', 'ended'), ('busy', 'holds'), ('no connection', 'ended'), ('another page', 'holds')])
def test_the_page_behind_waits_for_an_answer(browser, live_server, h, answer, session):
    """A read was refused while the page was drawn afresh. The question is asked again until it has an answer."""
    context, page = sign_in(browser, live_server, 'coordinator', route='people')
    try:
        shade, again = unchecked(page, lambda: renewed(page))
        held, asked, question = [], [], re.compile('/auth/session$')
        page.route('**/api/pulse', lambda route: held.append(route))
        again()
        wait_until(page, lambda: held, 'the page was not drawn afresh')
        reads_settled(page, held=held)
        if answer == 'no connection':  # the refusal itself is in doubt then
            renewed(page)
        if session == 'ended':
            end_sessions(h, page)
        page.evaluate('() => { const seen = ' + FRAME + '; window.__seen = 0; const look = () => { if (seen()) window.__seen++; requestAnimationFrame(look); }; look(); }')
        page.route(question, lambda route: (asked.append(route), NO_ANSWER[answer](route)))
        for route in held:  # before unroute, which would let them go itself
            route.fulfill(status=401, json=REFUSED)
        page.unroute('**/api/pulse')
        wait_until(page, lambda: len(asked) > 2 or page.evaluate('() => window.__seen'), 'the session was not asked about again')
        assert page.evaluate('() => window.__seen') == 0
        expect(shade).to_contain_text('could not be checked')
        page.unroute(question)
        if session == 'holds':
            expect(shade).to_have_count(0, timeout=20_000)
            assert page.evaluate(FRAME)
        else:
            expect(shade).to_contain_text('your session was ended', timeout=20_000)
            assert page.evaluate('() => window.__seen') == 0
    finally:
        context.close()


@pytest.mark.timeout(300)
@pytest.mark.parametrize('session', ['holds', 'ended'])
@pytest.mark.parametrize('answer', ['no connection', 'silence'])
def test_the_page_is_covered_again_when_the_session_stays_in_doubt(browser, live_server, h, answer, session):
    """The last question before the page is given back had no answer. The next refusal starts the usual wait anew."""
    context, page = sign_in(browser, live_server, 'coordinator', route='people')
    try:
        shade, again = unchecked(page, lambda: renewed(page))
        drawn, asked, held = [], [], []
        page.on('request', lambda r: drawn.append(r.url) if '/api/catalogues' in r.url else None)

        def question(route):
            asked.append(bool(drawn))
            if not drawn:
                route.continue_()
            elif answer == 'silence':
                held.append(route)
            else:
                route.abort()
        again()
        asks = re.compile('/auth/session$')
        page.route(asks, question)
        if answer == 'silence':
            wait_until(page, lambda: held, 'the session was not asked about again')
            page.clock.fast_forward(61_000)  # a question without an answer ends after a minute
        expect(shade).to_have_count(0, timeout=30_000)
        assert asked[-1]  # that question was asked, and nobody answered
        reads = refuse_reads(page, lambda: renewed(page))
        if session == 'ended':
            end_sessions(h, page)
        page.evaluate("window.dispatchEvent(new Event('online'))")
        expect(shade).to_be_visible(timeout=15_000)  # 3 s without a connection, 10 s in silence
        expect(shade).to_contain_text('could not be checked')
        page.unroute(reads)
        for route in held:
            route.abort()
        page.unroute(asks)
        if session == 'holds':
            expect(shade).to_have_count(0, timeout=30_000)
        else:
            expect(shade).to_contain_text('your session was ended', timeout=30_000)
            expect(page.locator('#department-nav')).to_be_hidden()
    finally:
        context.close()


@pytest.mark.parametrize(('who', 'covered'), [('staff', True), ('staff', False), ('changing-reader', True)],
                         ids=['another account, covered', 'another account, not yet covered', 'the same account'])
def test_a_form_waits_for_its_account(browser, live_server, h, who, covered):
    """The live stream had a fault and waits to try again. Meanwhile the session ended, and a role with it."""
    reader = Reader(browser, live_server, h, 'coordinator', 'approver')
    context, page = reader.context, reader.page
    try:
        context.add_init_script("""(() => { const Real = window.EventSource;
            window.EventSource = class extends Real { constructor(...a) { super(...a); window.__stream = this; } }; })()""")
        with page.expect_response(lambda r: '/api/events' in r.url):
            page.reload()
        navigate(page, 'home')
        navigate(page, 'requests')
        new_request(page, 'Other request').locator('textarea:visible').first.fill(TYPED)
        assert page.evaluate(SHOWN, TYPED)
        page.evaluate("""() => { const real = window.setTimeout; window.setTimeout = run => { window.__retry = run; return 0; };
            window.__stream.dispatchEvent(new MessageEvent('error', {data: '{"retry": true}'})); window.setTimeout = real; }""")
        end_sessions(h, page)
        same = who == 'changing-reader'
        if same:
            reader.lose('coordinator')
        assert context.request.post(live_server + '/auth/login', headers={'origin': live_server},
                                    data={'username': who, 'password': TEST_PASSWORD}).ok
        second = context.new_page()
        second.goto(live_server)
        expect(second.get_by_role('button', name=re.compile('^Account menu, '))).to_be_visible(timeout=20_000)
        shade = page.locator(SHADE)
        if covered:
            page.evaluate("window.dispatchEvent(new Event('online'))")
            expect(shade).to_be_visible(timeout=15_000)
        page.evaluate('() => window.__retry()')
        if same:
            page.evaluate("() => { window.dispatchEvent(new Event('blur')); window.dispatchEvent(new Event('focus')); }")
            given = page.get_by_role('dialog', name='What you typed')
            expect(given).to_be_visible(timeout=20_000)
            assert [box.input_value() for box in given.get_by_role('textbox').all()] == [TYPED] and not shade.count()
            return
        wait_until(page, lambda: not page.evaluate(SHOWN, TYPED), 'the form still stands')
        page.clock.install()
        for _ in range(24):
            later(page, 250)
            assert not page.evaluate(SHOWN, TYPED)
        if covered:
            expect(shade).to_be_visible()
    finally:
        context.close()


def test_a_name_typed_while_the_page_is_drawn_stays_until_the_person_goes_back(browser, live_server, h):
    """No live update is heard meanwhile: one could start the app again and take the sign-in away with what is typed."""
    context, page = sign_in(browser, live_server, 'coordinator', route='people')
    try:
        shade, again = unchecked(page, lambda: renewed(page))
        name = shade.get_by_label('Username or email', exact=True)
        expect(name.or_(shade.get_by_role('button', name='Use another account', exact=True)).first).to_be_visible()
        if not name.is_visible():
            shade.get_by_role('button', name='Use another account', exact=True).click()
        held, live = [], []
        page.route('**/api/pulse', lambda route: held.append(route))
        page.on('request', lambda r: live.append(r.url) if '/api/events?' in r.url else None)
        again()
        wait_until(page, lambda: held, 'the page was not drawn afresh')
        name.fill('sam')
        for route in held:
            route.continue_()
        page.unroute('**/api/pulse')
        back = shade.get_by_role('button', name=re.compile('^Continue as '))
        expect(back).to_be_visible(timeout=20_000)
        expect(name).to_have_value('sam')
        assert live == []
        name.fill('')
        expect(shade).to_have_count(0, timeout=20_000)
        wait_until(page, lambda: live, 'live updates did not start again')
    finally:
        context.close()


@pytest.mark.parametrize('pressed', [True, False], ids=['pressed', 'not pressed'])
def test_the_way_back_goes_when_its_session_ends(browser, live_server, h, pressed):
    """The form says so, and no button is left dead."""
    context, page, words = typed_form(browser, live_server)
    page.clock.install()
    try:
        shade = end(h, page)
        name = shade.get_by_label('Username or email', exact=True)
        expect(name.or_(shade.get_by_role('button', name='Use another account', exact=True)).first).to_be_visible()
        if not name.is_visible():
            shade.get_by_role('button', name='Use another account', exact=True).click()
        name.fill('sam')
        assert context.request.post(live_server + '/auth/login', headers={'origin': live_server},
                                    data={'username': 'coordinator', 'password': TEST_PASSWORD}).ok
        page.evaluate("() => { window.dispatchEvent(new Event('blur')); window.dispatchEvent(new Event('focus')); }")
        back = shade.get_by_role('button', name=re.compile('^Continue as '))
        expect(back).to_be_visible(timeout=12_000)
        later(page, 6_000)  # asked about again meanwhile, it stands
        expect(back).to_be_visible()
        end_sessions(h, page)
        if pressed:
            back.click()
        expect(back).to_have_count(0, timeout=12_000)
        expect(shade).to_contain_text('your session was ended')
        if pressed:
            expect(name).to_be_focused()
        expect(name).to_have_value('sam')
        expect(words).to_be_hidden()
    finally:
        context.close()


@pytest.mark.parametrize('who', ['same account', 'another account'])
def test_a_new_sign_in_is_asked_about_once_and_then_on_return(browser, live_server, h, who):
    """The page waits under its cover and does not use the new session by itself."""
    context, page, words = typed_form(browser, live_server)
    page.clock.install()
    assert page.evaluate(HELD, TYPED)

    def new_sign_in():
        end_sessions(h, page)
        assert context.request.post(live_server + '/auth/login', headers={'origin': live_server},
                                    data={'username': 'coordinator' if who == 'same account' else 'staff', 'password': TEST_PASSWORD}).ok
    try:
        shade, again = unchecked(page, new_sign_in)
        sent = []
        page.on('request', lambda r: sent.append(r.url) if '/api/' in r.url or r.url.endswith('/auth/session') else None)
        again()
        wait_until(page, lambda: sent, 'the session was not asked about again')
        expect(shade).to_contain_text('your session was ended')  # the answer is in
        later(page, 6_000)
        assert [url.replace(live_server, '') for url in sent] == ['/auth/session']
        expect(shade).to_be_visible()
        expect(words).to_be_hidden()
        page.evaluate("() => { window.__first = true; window.dispatchEvent(new Event('blur')); window.dispatchEvent(new Event('focus')); }")
        if who == 'same account':
            expect(shade).to_have_count(0, timeout=12_000)
            expect(words).to_have_value(TYPED)
        else:
            page.wait_for_function('() => window.__first === undefined')
            expect(page.get_by_role('button', name=re.compile('^Account menu, '))).to_be_visible(timeout=20_000)
            assert not page.evaluate(HELD, TYPED)
    finally:
        context.close()


def test_the_name_typed_to_sign_in_is_not_given_back(browser, live_server, h):
    reader = Reader(browser, live_server, h, 'coordinator', 'approver')
    page = reader.page
    try:
        navigate(page, 'requests')
        new_request(page, 'Record leave').locator('textarea:visible').first.fill(TYPED)
        shade = end(h, page)
        expect(shade.get_by_role('status')).to_be_visible()
        reader.lose('coordinator')
        if not shade.get_by_label('Username or email', exact=True).is_visible():
            shade.get_by_role('button', name='Use another account', exact=True).click()
        identify_again(shade, 'changing-reader')[1].click()
        given = page.get_by_role('dialog', name='What you typed')
        expect(given).to_be_visible(timeout=20_000)
        assert [box.input_value() for box in given.get_by_role('textbox').all()] == [TYPED]
    finally:
        reader.context.close()


def test_a_form_in_a_small_window_on_the_page_waits_too(browser, live_server, h):
    """Its button stands on the page, not in a window: neither a press nor a key in the sign-in closes it, and its words stay."""
    context, page = sign_in(browser, live_server, 'coordinator', route='people')
    try:
        page.evaluate("""() => importBundle('dom.js').then(dom => dom.popover(document.querySelector('#main button'), panel => {
            const reason = dom.field('Reason', 'text', '', {required: true}); reason.input.id = 'why-now';
            panel.append(dom.el('form', {}, reason.wrap)); }, {label: 'Reason'}))""")
        reason = page.locator('#why-now')
        reason.click()
        page.keyboard.type(TYPED)
        shade = end(h, page)
        expect(shade.get_by_role('status')).to_be_visible()
        shade.locator('.login-form-wrap').click(position={'x': 5, 'y': 5})
        page.keyboard.press('Escape')
        identify_again(shade, 'coordinator')[1].click()
        expect(shade).to_have_count(0)
        reads_settled(page)
        expect(reason).to_have_value(TYPED)
        expect(page.get_by_text('Close anyway?')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize(('kind', 'typed'), [('text', 'ab'), ('number', '12')])
def test_what_is_typed_straight_after_the_sign_in_lands_in_the_field(browser, live_server, h, kind, typed):
    context, page = sign_in(browser, live_server, 'coordinator', route='people')
    try:
        page.evaluate("""kind => importBundle('dom.js').then(dom => dom.popover(document.querySelector('#main button'), panel => {
            const field = dom.field('Amount', kind, ''); field.input.id = 'go-on';
            panel.append(dom.el('form', {}, field.wrap)); }, {label: 'Amount'}))""", kind)
        field = page.locator('#go-on')
        field.click()
        page.keyboard.type(typed)
        if kind == 'text':  # in the middle of a word too (a number does not say where its caret is)
            page.keyboard.press('ArrowLeft')
        for more in ('3', '4'):
            shade = end(h, page)
            expect(shade.get_by_role('status')).to_be_visible()
            identify_again(shade, 'coordinator')[1].click()
            expect(shade).to_have_count(0)
            page.keyboard.type(more)
            typed = typed[:-1] + more + typed[-1] if kind == 'text' else typed + more
            expect(field).to_have_value(typed)
    finally:
        context.close()


def test_a_page_opened_with_back_is_there_once_the_server_has_answered(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator', route='people')
    try:
        wait_until(page, lambda: page.evaluate(FRAME), 'the page was not drawn')
        search = page.locator('#main input[type=search]').first
        search.focus()
        held = []
        page.route('**/api/me', lambda route: held.append(route))
        assert not page.evaluate("() => { for (const kind of ['pagehide', 'pageshow']) window.dispatchEvent(new PageTransitionEvent(kind, {persisted: true})); return (" + FRAME + ')(); }')
        wait_until(page, lambda: held, 'the server was not asked')
        held[0].continue_()
        page.unroute('**/api/me')
        wait_until(page, lambda: page.evaluate(FRAME), 'the page did not come back')
        expect(search).to_be_focused()
        expect(page.locator(SHADE)).to_have_count(0)
    finally:
        context.close()
