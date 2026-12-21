"""maintenance, truthful sign-out: Sign out blanks the page at once ("Signing out…", nothing of the account in the DOM) and
shows sign-in only once the server has ended the session; a refused sign-out says "Couldn’t sign you out" with Try
again, never the sign-in form; Back after signing out shows no app page. A tab restored from the back/forward cache
(it missed the cross-tab sign-out message) asks the server once and shows sign-in when the session ended or another tab of
the device signed out since it loaded; the same session keeps the page. The restore is the page's own pageshow event
with persisted=true (the browser's cache itself is not under test)."""
import re
from contextlib import nullcontext

import pytest
from playwright.sync_api import expect

from .test_browser import PRIOR_APP, browser, live_server, prior_app_server, sign_in, expect_loaded, navigate, wait_held  # noqa: F401

pytestmark = pytest.mark.browser
ACCOUNT = re.compile(r'^Account menu, ')
# The sign-out marker under the neutral name, and under the previous bundle's (synthetic here) when the deployment
# names that prefix (storage_names.ts).
NEUTRAL_MARKER = 'rota.signed-out-at'
PRIOR_MARKER = f'{PRIOR_APP}.signed-out-at'
MARKERS = "() => Object.keys(localStorage).filter(key => key.endsWith('.signed-out-at')).sort()"
VALUES = 'keys => keys.map(key => localStorage.getItem(key))'
# The offline copy of the person's own duties (offline_duties.ts): it goes with the session on every sign-out path.
OFFLINE_KEY = 'rota.offline.duties.v1'
HOLD_OFFLINE_COPY = "key => localStorage.setItem(key, '{}')"
# Phone choices as this bundle keeps them (storage_names.ts): the neutral copy, recording the previous name's value
# beside it when the deployment names a previous prefix. Read back as present or not, per name.
HOLD_PHONE_CHOICES = """prior => { if (prior) sessionStorage.setItem(prior, '["rules"]');
    sessionStorage.setItem('rota.phone-continue', JSON.stringify({value: '["rules"]', legacy: prior ? '["rules"]' : null})); }"""
PHONE_CHOICES_HELD = """prior => [sessionStorage.getItem('rota.phone-continue'), prior && sessionStorage.getItem(prior)]
    .filter((value, i) => !i || prior).map(value => value !== null)"""
COUNT_SIGN_OUT_POSTS = '''() => {
    const post = BroadcastChannel.prototype.postMessage;
    window.signOutChannels = [];
    BroadcastChannel.prototype.postMessage = function (message) {
        if (message === 'signing-out') window.signOutChannels.push(this.name);
        return post.call(this, message);
    };
}'''


def start_sign_out(page):
    page.get_by_role('button', name=ACCOUNT).click()
    page.get_by_role('menuitem', name='Sign out', exact=True).click()


def nothing_of_the_account(page, name):
    expect(page.get_by_role('button', name=ACCOUNT)).to_have_count(0)
    expect(page.locator('dialog, nav, .asl-result')).to_have_count(0)
    assert name not in page.evaluate('document.body.innerText')


def test_sign_out_blanks_at_once_and_signs_in_only_when_the_server_answers(browser, live_server):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        expect_loaded(page, 'home')
        name = page.evaluate("fetch('/api/me').then(r=>r.json()).then(m=>m.display_name)")
        navigate(page, 'people')
        page.evaluate(COUNT_SIGN_OUT_POSTS)
        held = []
        page.route('**/auth/logout', lambda route: held.append(route))
        start_sign_out(page)
        expect(page.get_by_role('heading', name='Signing out…', exact=True)).to_be_visible()
        nothing_of_the_account(page, name)
        expect(page.get_by_role('heading', name='Sign in', exact=True)).to_have_count(0)
        assert len(held) == 1
        # No previous prefix is served here: the neutral channel and marker only.
        assert page.evaluate('window.signOutChannels') == ['rota-session']
        assert page.evaluate(MARKERS) == [NEUTRAL_MARKER] and int(page.evaluate(VALUES, [NEUTRAL_MARKER])[0]) > 0
        held[0].continue_()
        expect(page.get_by_role('heading', name='Sign in', exact=True)).to_be_visible()
        assert len(held) == 1
        assert page.request.get(live_server + '/api/me').status == 401
        page.go_back()
        expect(page.get_by_role('heading', name='Sign in', exact=True)).to_be_visible()
        nothing_of_the_account(page, name)
    finally:
        context.close()


def test_a_transition_deployment_signs_out_under_both_names(browser, prior_app_server):
    # Tabs still on the previous bundle listen on its channel and read its marker until the transition ends.
    context, page = sign_in(browser, prior_app_server, 'coordinator')
    try:
        expect_loaded(page, 'home')
        page.evaluate(COUNT_SIGN_OUT_POSTS)
        held = []
        page.route('**/auth/logout', lambda route: held.append(route))
        start_sign_out(page)
        expect(page.get_by_role('heading', name='Signing out…', exact=True)).to_be_visible()
        assert page.evaluate('window.signOutChannels') == ['rota-session', f'{PRIOR_APP}-session']
        markers = page.evaluate(VALUES, [NEUTRAL_MARKER, PRIOR_MARKER])
        assert int(markers[0]) > 0 and markers[0] == markers[1]
        held[0].continue_()
        expect(page.get_by_role('heading', name='Sign in', exact=True)).to_be_visible()
        assert page.request.get(prior_app_server + '/api/me').status == 401
        assert page.evaluate(VALUES, [NEUTRAL_MARKER, PRIOR_MARKER]) == markers
    finally:
        context.close()


@pytest.mark.parametrize('refused', [NEUTRAL_MARKER, PRIOR_MARKER], ids=['neutral-refused', 'legacy-refused'])
def test_each_sign_out_marker_is_written_when_the_other_is_refused(browser, prior_app_server, refused):
    # A full or blocked store refuses one name: the other is still written, so tabs that read it can tell.
    context, page = sign_in(browser, prior_app_server, 'coordinator')
    try:
        expect_loaded(page, 'home')
        page.evaluate('''key => {
            const put = Storage.prototype.setItem;
            Storage.prototype.setItem = function (k, v) {
                if (k === key) throw new DOMException('Refused', 'QuotaExceededError');
                return put.call(this, k, v);
            };
        }''', refused)
        start_sign_out(page)
        expect(page.get_by_role('heading', name='Sign in', exact=True)).to_be_visible()
        written = PRIOR_MARKER if refused == NEUTRAL_MARKER else NEUTRAL_MARKER
        values = page.evaluate(VALUES, [written, refused])
        assert values[1] is None and int(values[0]) > 0
        assert page.request.get(prior_app_server + '/api/me').status == 401
    finally:
        context.close()


def test_a_refused_sign_out_says_so_and_try_again_sends_it_again(browser, live_server):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        expect_loaded(page, 'home')
        name = page.evaluate("fetch('/api/me').then(r=>r.json()).then(m=>m.display_name)")
        page.route('**/auth/logout', lambda route: route.fulfill(
            status=503, content_type='application/json', body='{"error":{"code":"UNAVAILABLE","message":"Synthetic outage"}}'))
        start_sign_out(page)
        main = page.locator('#main.boot-failed')
        expect(main.get_by_role('heading', name='Couldn’t sign you out', exact=True)).to_be_visible()
        expect(main.get_by_role('alert')).to_have_text('You may still be signed in on this device.')
        again = main.get_by_role('button', name='Try again', exact=True)
        expect(again).to_be_focused()
        expect(page.get_by_role('heading', name='Sign in', exact=True)).to_have_count(0)
        nothing_of_the_account(page, name)
        page.unroute('**/auth/logout')
        again.click()
        expect(page.get_by_role('heading', name='Sign in', exact=True)).to_be_visible()
        assert page.request.get(live_server + '/api/me').status == 401
    finally:
        context.close()


RESTORED = "window.dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true}))"


# How the tab is restored: (served by a transition deployment, the markers set (name: since this page loaded), what follows).
RESTORE_CASES = {
    'another tab signed out': (False, {NEUTRAL_MARKER: True}, 'signed out'),
    'session ended': (False, None, 'signed out'),
    'session ended during recovery': (False, None, 'signed out'),
    'same session': (False, None, 'kept'),
    'previous bundle signed out': (True, {PRIOR_MARKER: True}, 'signed out'),
    'newer previous marker': (True, {PRIOR_MARKER: True, NEUTRAL_MARKER: False}, 'signed out'),
    'newer neutral marker': (True, {PRIOR_MARKER: False, NEUTRAL_MARKER: True}, 'signed out'),
    # No previous prefix served: another bundle's marker is not this page's, so it asks the server, which keeps it.
    'unnamed previous marker': (False, {PRIOR_MARKER: True}, 'kept'),
}


@pytest.mark.parametrize('how', list(RESTORE_CASES))
def test_a_tab_restored_from_the_page_cache_checks_the_session(browser, request, how):
    transition, markers, outcome = RESTORE_CASES[how]
    origin = request.getfixturevalue('prior_app_server' if transition else 'live_server')
    prior = f'{PRIOR_APP}.phone-continue' if transition else None
    context, page = sign_in(browser, origin, 'coordinator')
    try:
        expect_loaded(page, 'home')
        name = page.evaluate("fetch('/api/me').then(r=>r.json()).then(m=>m.display_name)")
        if markers:
            page.evaluate('entries => {for (const [key, recent] of Object.entries(entries)) '
                          'localStorage.setItem(key, recent ? String(Date.now()) : "1");}', markers)
        page.evaluate(HOLD_OFFLINE_COPY, OFFLINE_KEY)
        page.evaluate(HOLD_PHONE_CHOICES, prior)
        held = page.evaluate(PHONE_CHOICES_HELD, prior)
        assert held == [True] * len(held)
        config = []  # the sign-in form's server settings, held: everything of the account must go before they answer
        page.route('**/auth/config', lambda route: config.append(route))
        recovering = how == 'session ended during recovery'
        ended = how == 'session ended' or recovering
        if ended:
            context.clear_cookies()
        if recovering:
            # A background 401 starts a resume dialog before pageshow replaces the whole page.
            assert page.evaluate("""async () => {
                const api = await window.importBundle('api.js');
                return api.freshBackground('/api/me').catch(error => error.status);
            }""") == 401
            wait_held(page, config)
        asks = outcome == 'kept' or not markers  # signed out by a marker: no need to ask the server
        with page.expect_response(lambda r: r.url.endswith('/api/me')) if asks else nullcontext() as check:
            page.evaluate(RESTORED)
        if asks:
            assert check.value.status == (401 if ended else 200)
        if outcome == 'kept':
            expect(page.get_by_role('button', name=ACCOUNT)).to_be_visible()
            expect(page.get_by_role('heading', name='Sign in', exact=True)).to_have_count(0)
            assert page.evaluate('key => localStorage.getItem(key)', OFFLINE_KEY) == '{}'  # kept: the same session
            assert page.evaluate(PHONE_CHOICES_HELD, prior) == held
            assert not config
        else:
            expect(page.locator('#main.boot[aria-busy="true"]')).to_be_visible()
            wait_held(page, config, count=2 if recovering else 1)
            # While the sign-in form waits on the server: none of the account's page, offline copy or phone choices.
            nothing_of_the_account(page, name)
            expect(page.get_by_role('heading', name='Sign in', exact=True)).to_have_count(0)
            assert page.evaluate('key => localStorage.getItem(key)', OFFLINE_KEY) is None
            assert page.evaluate(PHONE_CHOICES_HELD, prior) == [False] * len(held)
            # The first request may belong to the superseded resume dialog. Release the sign-in form's too.
            for route in config:
                route.continue_()
            page.unroute('**/auth/config')
            expect(page.get_by_role('heading', name='Sign in', exact=True)).to_be_visible()
            nothing_of_the_account(page, name)
    finally:
        context.close()


@pytest.mark.parametrize('prefix', [PRIOR_APP, 'rota'], ids=['legacy', 'neutral'])
def test_either_broadcast_channel_signs_out_an_active_tab(browser, prior_app_server, prefix):
    context, page = sign_in(browser, prior_app_server, 'coordinator')
    try:
        expect_loaded(page, 'home')
        page.evaluate(HOLD_OFFLINE_COPY, OFFLINE_KEY)
        with page.expect_response('**/auth/logout') as ended:
            page.evaluate('''name => {
                const channel = new BroadcastChannel(name);
                channel.postMessage('signing-out');
                channel.close();
            }''', f'{prefix}-session')
        assert ended.value.ok
        expect(page.get_by_role('heading', name='Sign in', exact=True)).to_be_visible()
        assert page.request.get(prior_app_server + '/api/me').status == 401
        # Signed out by a tab on either bundle, this tab removes its offline copy of the duties too.
        assert page.evaluate('key => localStorage.getItem(key)', OFFLINE_KEY) is None
    finally:
        context.close()
