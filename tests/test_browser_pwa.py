"""The installable app and its alerts (mockups P1–P5, PLAN D27–D36): manifest and icons, the worker under CSP, the
install offer once, consent per device, My notifications and the department's policy.

Everything runs against the real push API (build/contracts/PWA-BE.md) with an ephemeral sender key. Browser push
transport and the OS permission prompt cannot be exercised headless: `MOCK_PUSH` stands in for PushManager and
Notification.requestPermission only, with a real P-256 browser key so the server's own validation runs.
"""
import base64
import json
import os
import re
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from playwright.sync_api import Error as PlaywrightError, expect
from packages.contracts.schemas import ABSENCE_REPORT_LABEL

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .test_browser import reads_settled, browser, live_server, sign_in, navigate, open_config, expect_loaded, route_fetch, holding  # noqa: F401

# The shell reports alerts as denied, and the settings then show other controls.
pytestmark = [pytest.mark.browser, pytest.mark.full_browser]
PHONE = {'width': 390, 'height': 844}
IPHONE_SAFARI = ('Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) '
                 'Version/18.0 Mobile/15E148 Safari/604.1')
b64 = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


@pytest.fixture
def push(h):
    """The server's push sender, ready: an ephemeral VAPID key (memory and the disposable database only, never printed)
    and the system switch on. Each test turns the department policy on itself. List it before live_server."""
    key = ec.generate_private_key(ec.SECP256R1())
    h.server_env = {**getattr(h, 'server_env', {}), 'FMUC_DATA_KEY': os.urandom(32).hex(),
                    'FMUC_VAPID_PRIVATE_KEY': b64(key.private_numbers().private_value.to_bytes(32, 'big')),
                    'FMUC_VAPID_KEY_ID': 'test-active', 'FMUC_VAPID_SUBJECT': 'mailto:push@example.org'}
    h.command('operator', 'pwa.system.update', {**s.PwaSystemSettings(enabled=True).model_dump(), 'reason': 'Enable disposable push'}, revision=1)
    h.public_key = b64(key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
    return h


def policy(h, revision=1, **values):
    """The department's alert policy (admin command, as Configuration › Notifications saves it)."""
    return h.command('admin', 'notification.policy.update', {'department_id': h.seed['department_id'], 'push_enabled': True,
                     'lock_screen_detail': 'event_date', 'reason': 'Department alerts for the test', **values}, revision=revision)


def department_email(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).email_settings = s.EmailSettings(
            smtp_enabled=True, sender_address='rota@example.org', smtp_host='relay.example.org').model_dump(mode='json')


def commands(context):
    """The commands this browser sends, in order (kind, payload, expected_revision)."""
    sent = []
    context.on('request', lambda r: sent.append(r.post_data_json) if r.url.endswith('/api/commands') and r.method == 'POST' else None)
    return lambda kind: [{**c['payload'], 'expected_revision': c.get('expected_revision')} for c in sent if c['kind'] == kind]


# The device's side: what PushManager and the permission prompt would do, recorded across reloads.
MOCK_PUSH = '''(() => {
  const state = JSON.parse(localStorage.getItem('test.push') || '{"permission":"default"}');
  const save = () => localStorage.setItem('test.push', JSON.stringify(state));
  const failure = () => sessionStorage.getItem('test.push.failure');
  Object.defineProperty(Notification, 'permission', {configurable: true, get: () => state.permission});
  Notification.requestPermission = async () => { state.asked = (state.asked || 0) + 1; state.permission = state.answer || 'granted'; save(); return state.permission; };
  const sub = () => state.endpoint ? {endpoint: state.endpoint, expirationTime: null,
    options: {applicationServerKey: state.key ? Uint8Array.from(atob(state.key.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0)).buffer : null},
    toJSON: () => ({endpoint: state.endpoint, expirationTime: null, keys: __BROWSER_KEYS__}),
    unsubscribe: async () => {
      if (failure() === 'unsubscribe') return false;
      state.endpoint = null; save(); return true; }} : null;
  PushManager.prototype.getSubscription = async function () { return sub(); };
  PushManager.prototype.subscribe = async function (options) {
    if (failure() === 'subscribe') throw new DOMException('Refused for the test', 'AbortError');
    state.key = btoa(String.fromCharCode(...new Uint8Array(options.applicationServerKey))).replace(/\\+/g, '-').replace(/\\//g, '_').replace(/=+$/, '');
    if (state.nextEndpoint) { state.endpoint = state.nextEndpoint; save(); return sub(); }
    state.endpoint = 'https://fcm.googleapis.com/fcm/send/test-endpoint'; save(); return sub(); };
})();'''
_browser = ec.generate_private_key(ec.SECP256R1())
MOCK_PUSH = MOCK_PUSH.replace('__BROWSER_KEYS__', json.dumps({
    'p256dh': b64(_browser.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)),
    'auth': b64(os.urandom(16))}))
pushed = lambda page: page.evaluate("JSON.parse(localStorage.getItem('test.push') || '{}')")


def _notifications(page, count):
    """The alerts the worker showed, once there are `count`. showNotification resolves once its alert is shown
    (WHATWG Notifications), while getNotifications lists only alerts the platform still displays, and the platform
    may close one at any moment: Chromium without a desktop notification service drops a popup once it is shown."""
    page.wait_for_function('count => window.pushShowOutcomes.filter(o => o.outcome === "resolved").length >= count', arg=count)
    return page.evaluate('() => window.pushShowOutcomes.filter(o => o.outcome === "resolved")')


def _account(page, item):
    page.get_by_role('button', name=re.compile('^Account menu, ')).click()
    page.get_by_role('menuitem', name=item, exact=True).click()


def _device(page):
    panel = page.locator('.np-panel')
    expect(panel.get_by_role('heading', name='This device')).to_be_visible()
    return panel


def test_manifest_icons_and_head_make_the_app_installable(browser, live_server):
    context = browser.new_context()
    page = context.new_page()
    try:
        page.goto(live_server)
        expect(page.get_by_role('heading', name='Sign in', exact=True)).to_be_visible()
        expect(page.locator('.app-offer')).to_have_count(0)  # D31: nothing on sign-in
        head = page.evaluate('''async () => {
            const link = document.querySelector('link[rel=manifest]').href, manifest = await (await fetch(link)).json();
            return {manifest, icons: manifest.icons.map(i => ({...i, src: new URL(i.src, link).href})),
              apple: document.querySelector('link[rel=apple-touch-icon]').href,
              themes: [...document.querySelectorAll('meta[name=theme-color]')].map(m => m.media)};
        }''')
        manifest = head['manifest']
        assert (manifest['id'], manifest['start_url'], manifest['scope'], manifest['display']) == ('/', '/', '/', 'standalone')
        assert manifest['short_name'] == s.BRANDING_DEFAULTS['short_name']
        assert sorted(head['themes']) == ['(prefers-color-scheme: dark)', '(prefers-color-scheme: light)']
        # D36: PNG icons generated from the branding emblem, 192 and 512 for any purpose and maskable, and the 180 Apple icon.
        assert {(i['sizes'], i['purpose']) for i in head['icons']} == {(f'{n}x{n}', p) for n in (192, 512) for p in ('any', 'maskable')}
        for url, size in [(i['src'], int(i['sizes'].split('x')[0])) for i in head['icons']] + [(head['apple'], 180)]:
            png = page.request.get(url)
            assert png.ok and png.headers['content-type'] == 'image/png', url
            body = png.body()
            assert body[:8] == b'\x89PNG\r\n\x1a\n' and int.from_bytes(body[16:20], 'big') == int.from_bytes(body[20:24], 'big') == size
            assert body[25] == 2, 'opaque RGB: launchers draw no see-through corners'
    finally:
        context.close()


def test_worker_registers_under_csp_and_shows_a_visible_alert_for_every_push(browser, live_server):
    context, page = sign_in(browser, live_server, 'staff', service_workers='allow')
    errors = []
    worker_errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    try:
        context.grant_permissions(['notifications'], origin=live_server)
        assert "script-src 'self'" in page.request.get(live_server + '/').headers['content-security-policy']
        page.evaluate('() => navigator.serviceWorker.ready')
        cdp = context.new_cdp_session(page)
        registrations = []
        cdp.on('ServiceWorker.workerRegistrationUpdated', lambda e: registrations.extend(e['registrations']))
        cdp.on('ServiceWorker.workerErrorReported', lambda e: worker_errors.append(e['errorMessage']['errorMessage']))
        cdp.send('ServiceWorker.enable')  # reports the registration; the next round trip delivers the event
        page.wait_for_function('() => navigator.serviceWorker.controller !== null')
        registration = next(r for r in registrations if r['scopeURL'] == live_server + '/' and not r['isDeleted'])
        permission, script = page.evaluate('''() => {
            window.pushShowOutcomes = [];
            navigator.serviceWorker.addEventListener('message', ({data}) => {
                if (data?.type === 'test-push-show') window.pushShowOutcomes.push(data);
            });
            return [Notification.permission, navigator.serviceWorker.controller.scriptURL];
        }''')
        worker = next((w for w in context.service_workers if w.url == script), None) or context.wait_for_event(
            'serviceworker', predicate=lambda w: w.url == script)
        probe = 'worker target unavailable'
        if worker is not None:
            try:
                worker.evaluate('''async () => {
                    const clients = await self.clients.matchAll({type: 'window'});
                    const proto = ServiceWorkerRegistration.prototype, show = proto.showNotification;
                    const record = (title, outcome, extra) => {
                        for (const client of clients) client.postMessage({type: 'test-push-show', title, outcome, ...extra});
                    };
                    proto.showNotification = async function (title, options) {
                        record(title, 'started');
                        try { await show.call(this, title, options); }
                        catch (error) { record(title, 'rejected', {error: String(error)}); throw error; }
                        record(title, 'resolved', {body: options.body, url: options.data.url});
                    };
                }''')
                probe = 'installed on the controlling worker'
            except PlaywrightError as error:
                probe = str(error)
        # The app is open and visible: the alert still shows (iOS revokes permission after a silent push). An
        # unreadable payload still shows one, with the app's name.
        shown = None
        try:
            for data in (json.dumps({'v': 1, 'title': 'Duty changed', 'body': 'Open Rota to see it', 'url': '/#inbox', 'unread': 3}), 'not json'):
                cdp.send('ServiceWorker.deliverPushMessage', {'origin': live_server, 'registrationId': registration['registrationId'], 'data': data})
            _notifications(page, 2)
            # Issue 1631: the platform closes shown alerts on its own; an alert it has closed was still shown.
            page.evaluate('async () => (await (await navigator.serviceWorker.ready).getNotifications()).forEach(n => n.close())')
            shown = _notifications(page, 2)
            assert {(n['title'], n['body']) for n in shown} == {('Duty changed', 'Open Rota to see it'), (s.BRANDING_DEFAULTS['short_name'], 'You have a rota update')}
            assert {n['url'] for n in shown} == {live_server + '/#inbox'}
        except (AssertionError, PlaywrightError) as failure:
            try:
                current, outcomes = page.evaluate('() => [Notification.permission, window.pushShowOutcomes]')
            except PlaywrightError as error:
                current, outcomes = 'unavailable', str(error)
            failure.add_note(f'Push evidence: permission before={permission}, after={current}; probe={probe}; '
                             f'showNotification={outcomes!r}; worker errors={worker_errors!r}; listed={shown!r}')
            raise
        # Signing in, its CSRF cookie and the start-up screen are untouched by the worker: the app still works.
        navigate(page, 'requests')
        assert not errors, errors
    finally:
        context.close()


def _offer_install(page):
    page.evaluate('''() => { const e = new Event('beforeinstallprompt'); window.__prompted = 0;
        e.prompt = async () => { window.__prompted++; }; e.userChoice = Promise.resolve({outcome: 'dismissed'});
        window.dispatchEvent(e); }''')


def test_install_is_offered_once_on_phone_home_and_stays_in_the_account_menu(browser, live_server):
    context, page = sign_in(browser, live_server, 'staff', viewport=PHONE, phone_notice=True)
    try:
        offer = page.locator('.app-offer[data-offer=install]')
        expect(offer).to_have_count(0)  # until the browser says it can install
        _offer_install(page)
        expect(offer.get_by_role('button', name='Install', exact=True)).to_be_visible()
        offer.get_by_role('button', name='Install', exact=True).click()
        page.wait_for_function('() => window.__prompted === 1')  # the browser's own install dialog
        _offer_install(page)
        offer.get_by_role('button', name='Not now', exact=True).click()
        expect(offer).to_have_count(0)
        page.reload()
        expect_loaded(page, 'home')
        _offer_install(page)
        page.get_by_role('button', name=re.compile('^Account menu, ')).click()
        expect(page.get_by_role('menuitem', name='Install app', exact=True)).to_be_visible()  # D31: still reachable
        expect(offer).to_have_count(0)  # D31: no repeat after Not now
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'staff')
    try:
        _offer_install(page)
        page.get_by_role('button', name=re.compile('^Account menu, ')).click()
        expect(page.get_by_role('menuitem', name='Install app', exact=True)).to_be_visible()
        expect(page.locator('.app-offer')).to_have_count(0)  # a computer's Home has no row
    finally:
        context.close()


def test_an_iphone_tab_gets_the_add_to_home_screen_guide_not_alerts(browser, push, live_server):
    policy(push)
    context, page = sign_in(browser, live_server, 'staff', viewport=PHONE, phone_notice=True, user_agent=IPHONE_SAFARI, has_touch=True, is_mobile=True)
    try:
        offer = page.locator('.app-offer[data-offer=install]')
        offer.get_by_role('button', name='How to add', exact=True).click()
        guide = page.get_by_role('dialog', name=f"Add {s.BRANDING_DEFAULTS['short_name']} to your Home Screen")
        expect(guide.locator('.install-steps li')).to_have_count(4)
        guide.get_by_role('button', name='Using Chrome or Edge?').click()
        expect(guide.locator('.install-steps li')).to_have_count(3)
        guide.get_by_role('button', name='Done', exact=True).click()
        offer.get_by_role('button', name='Not now', exact=True).click()
        # The server is ready, but a browser tab on iPhone cannot receive alerts: the guide instead of Turn on.
        expect(page.locator('.app-offer[data-offer=alerts]')).to_have_count(0)
        _account(page, 'Notifications')
        device = _device(page)
        expect(device.get_by_text('Add to Home Screen to get alerts')).to_be_visible()
        expect(device.get_by_role('button', name='Turn on', exact=True)).to_have_count(0)
    finally:
        context.close()


def test_alerts_are_turned_on_only_by_the_persons_tap_and_can_be_tested_and_turned_off(browser, push, live_server):
    policy(push)
    context, page = sign_in(browser, live_server, 'staff', viewport=PHONE, phone_notice=True, service_workers='allow')
    try:
        sent = commands(context)
        context.add_init_script(MOCK_PUSH)
        page.reload()
        expect_loaded(page, 'home')
        row = page.locator('.app-offer[data-offer=alerts]')
        expect(row.get_by_role('button', name='Turn on', exact=True)).to_be_visible()
        assert not pushed(page).get('asked'), 'no system question on page load'
        row.get_by_role('button', name='Turn on', exact=True).click()
        expect(page.get_by_text(re.compile('^Alerts are on for this '))).to_be_visible()
        state = pushed(page)
        assert state['asked'] == 1 and state['key'] == push.public_key  # subscribed to this server's sender key
        [subscribed] = sent('push.subscribe')
        assert subscribed['endpoint'] == 'https://fcm.googleapis.com/fcm/send/test-endpoint' and subscribed['key_id'] == 'test-active'
        assert subscribed['explicit_consent'] is True and subscribed['expiration_time'] is None
        expect(row).to_have_count(0)
        page.reload()
        expect_loaded(page, 'home')
        expect(page.locator('.app-offer')).to_have_count(0)
        _account(page, 'Notifications')
        device = _device(page)
        expect(device.get_by_text(re.compile('(^A|a)lerts on$'))).to_be_visible()
        device.get_by_role('button', name='Send a test', exact=True).click()
        expect(page.get_by_text('Test sent. It should show on this device shortly.')).to_be_visible()
        [tested] = sent('push.test')
        device.get_by_role('button', name='Turn off', exact=True).click()
        expect(device.get_by_role('button', name='Turn on', exact=True)).to_be_visible()
        assert sent('push.unsubscribe')[0]['installation_id'] == tested['installation_id'] and pushed(page)['endpoint'] is None
        assert push.get('staff', '/api/me/push')['installations'][0]['state'] == 'revoked'
    finally:
        context.close()


def test_blocked_alerts_show_the_settings_steps(browser, push, live_server):
    policy(push)
    context, page = sign_in(browser, live_server, 'staff', service_workers='allow')
    try:
        context.add_init_script("localStorage.setItem('test.push', JSON.stringify({permission: 'denied'}));" + MOCK_PUSH)
        page.reload()
        expect_loaded(page, 'home')
        _account(page, 'Notifications')
        device = _device(page)
        expect(device.get_by_text('Off', exact=True)).to_be_visible()
        expect(device.locator('.np-steps li')).to_have_count(3)
        expect(device.get_by_role('button', name='Turn on', exact=True)).to_have_count(0)
    finally:
        context.close()


@pytest.fixture
def push_panel(browser, push, live_server):
    policy(push)
    context, page = sign_in(browser, live_server, 'staff', service_workers='allow')
    try:
        context.add_init_script(MOCK_PUSH)
        page.reload()
        expect_loaded(page, 'home')
        _account(page, 'Notifications')
        yield context, page, _device(page)
    finally:
        context.close()


def _refuse_push_write(page, kind):
    def refuse(route):
        if route.request.post_data_json['kind'] == kind:
            return route.fulfill(status=409, json={'error': {'code': 'STALE_REVISION', 'message': 'Refused for the test.'}})
        route.continue_()
    page.route('**/api/commands', refuse)


def test_detached_notifications_panel_stops_reading_device_status(push_panel):
    _, page, panel = push_panel
    redraw = '''async () => {
        const pwa = await window.importBundle('pwa.js');
        pwa.forgetPushStatus();
        window.dispatchEvent(new Event('appinstalled'));
    }'''
    with page.expect_response('**/api/me/push'):
        page.evaluate(redraw)
    expect(panel.get_by_text('Alerts off', exact=True)).to_be_visible()
    panel.evaluate('panel => panel.remove()')
    reads = page.evaluate('''async () => {
        const before = window.fetch;
        let reads = 0;
        window.fetch = (...args) => {
            if (args[0] === '/api/me/push') reads++;
            return before(...args);
        };
        try {
            const pwa = await window.importBundle('pwa.js');
            pwa.forgetPushStatus();
            window.dispatchEvent(new Event('appinstalled'));
            window.dispatchEvent(new Event('appinstalled'));
            await Promise.resolve();
            return reads;
        } finally { window.fetch = before; }
    }''')
    assert reads == 0


def test_browser_subscribe_refusal_leaves_alerts_off(push_panel, push):
    context, page, panel = push_panel
    sent = commands(context)
    page.evaluate("sessionStorage.setItem('test.push.failure', 'subscribe')")
    panel.get_by_role('button', name='Turn on', exact=True).click()
    expect(panel.get_by_role('alert').get_by_text('Couldn’t turn on alerts on this device.', exact=True)).to_be_visible()
    expect(panel.get_by_text('Alerts off', exact=True)).to_be_visible()
    assert not sent('push.subscribe') and not push.get('staff', '/api/me/push')['installations']
    page.evaluate("sessionStorage.removeItem('test.push.failure')")
    assert page.evaluate("localStorage.getItem('rota.push.change')") is None
    page.reload()
    expect_loaded(page, 'home')
    _account(page, 'Notifications')
    expect(panel.get_by_text('Alerts off', exact=True)).to_be_visible()
    expect(panel.get_by_role('alert')).to_have_count(0)
    panel.get_by_role('button', name='Turn on', exact=True).click()
    expect(panel.get_by_text('Alerts on', exact=True)).to_be_visible()
    assert len(sent('push.subscribe')) == 1


def test_key_change_keeps_the_server_record_until_repair_succeeds(push_panel, push):
    context, page, panel = push_panel
    sent = commands(context)
    panel.get_by_role('button', name='Turn on', exact=True).click()
    expect(panel.get_by_text('Alerts on', exact=True)).to_be_visible()
    [old] = push.get('staff', '/api/me/push')['installations']
    with transaction(push.app.state.engine, write=True) as db:
        db.get(m.PushSubscriptionVersion, old['subscription_id']).vapid_key_id = 'old-test-key'
    page.evaluate('''() => {
        const state = JSON.parse(localStorage.getItem('test.push'));
        state.nextEndpoint = state.endpoint + '-replacement';
        state.key = 'AQ';
        localStorage.setItem('test.push', JSON.stringify(state));
    }''')
    _refuse_push_write(page, 'push.rotate')
    page.reload()
    expect_loaded(page, 'home')
    _account(page, 'Notifications')
    expect(panel.get_by_role('alert').get_by_text('Couldn’t turn on alerts again on this device.', exact=True)).to_be_visible()
    expect(panel.get_by_text('Alerts stopped on this device', exact=True)).to_be_visible()
    assert pushed(page)['key'] == push.public_key and pushed(page)['asked'] == 1
    [rotation] = sent('push.rotate')
    assert rotation['installation_id'] == old['id'] and rotation['endpoint'] == pushed(page)['endpoint']
    [partial] = push.get('staff', '/api/me/push')['installations']
    assert partial['subscription_id'] == old['subscription_id'] and partial['key_id'] == 'old-test-key'
    page.unroute('**/api/commands')
    page.reload()
    expect_loaded(page, 'home')
    _account(page, 'Notifications')
    expect(panel.get_by_text('Alerts on', exact=True)).to_be_visible()
    assert pushed(page)['endpoint'] == rotation['endpoint'] and pushed(page)['asked'] == 1
    [repaired] = push.get('staff', '/api/me/push')['installations']
    assert repaired['id'] == old['id'] and repaired['subscription_id'] != old['subscription_id']
    assert repaired['key_id'] == old['key_id']


def test_repair_shows_when_the_browser_cannot_save_the_change(push_panel, push):
    context, page, panel = push_panel
    sent = commands(context)
    panel.get_by_role('button', name='Turn on', exact=True).click()
    expect(panel.get_by_text('Alerts on', exact=True)).to_be_visible()
    [own] = push.get('staff', '/api/me/push')['installations']
    with transaction(push.app.state.engine, write=True) as db:
        db.get(m.PushInstallation, own['id']).state = 'repair_required'
    context.add_init_script('''(() => {
        const set = Storage.prototype.setItem;
        Storage.prototype.setItem = function (key, value) {
            if (this === localStorage && key === 'rota.push.change')
                throw new DOMException('Refused for the test', 'QuotaExceededError');
            set.call(this, key, value);
        };
    })();''')
    page.reload()
    expect_loaded(page, 'home')
    _account(page, 'Notifications')
    expect(panel.get_by_role('alert').get_by_text(
        'Couldn’t save the alert change in this browser. Try again.', exact=True)).to_be_visible()
    assert not sent('push.rotate')
    assert push.get('staff', '/api/me/push')['installations'][0]['state'] == 'repair_required'


def _refuse_device_binding(page):
    page.evaluate('''() => {
        const set = Storage.prototype.setItem;
        Storage.prototype.setItem = function (key, value) {
            if (this === localStorage && key === 'rota.push.bound')
                throw new DOMException('Refused for the test', 'QuotaExceededError');
            set.call(this, key, value);
        };
    }''')


def test_refused_device_binding_rolls_back_alert_setup(push_panel, push):
    context, page, panel = push_panel
    sent = commands(context)
    _refuse_device_binding(page)
    panel.get_by_role('button', name='Turn on', exact=True).click()
    expect(panel.get_by_role('alert').get_by_text(
        'Couldn’t save the alert change in this browser. Try again.', exact=True)).to_be_visible()
    [own] = push.get('staff', '/api/me/push')['installations']
    assert own['state'] == 'revoked' and pushed(page)['endpoint'] is None
    assert sent('push.unsubscribe')[0]['installation_id'] == own['id']
    assert page.evaluate("localStorage.getItem('rota.push.change')") is None


def test_refused_device_binding_retries_browser_cleanup_without_repeating_revocation(push_panel, push):
    context, page, panel = push_panel
    sent = commands(context)
    _refuse_device_binding(page)
    page.evaluate("sessionStorage.setItem('test.push.failure', 'unsubscribe')")
    panel.get_by_role('button', name='Turn on', exact=True).click()
    expect(panel.get_by_role('button', name='Turn off', exact=True)).to_be_visible()
    [own] = push.get('staff', '/api/me/push')['installations']
    assert own['state'] == 'revoked' and pushed(page)['endpoint']
    assert page.evaluate("localStorage.getItem('rota.push.change')") == 'off-cleanup'
    page.evaluate("sessionStorage.removeItem('test.push.failure')")
    page.reload()
    expect_loaded(page, 'home')
    page.wait_for_function("() => JSON.parse(localStorage.getItem('test.push')).endpoint === null "
                           "&& !localStorage.getItem('rota.push.change')")
    assert [command['installation_id'] for command in sent('push.unsubscribe')] == [own['id']]
    assert page.evaluate("localStorage.getItem('rota.push.change')") is None


@pytest.mark.parametrize('fails_at', ['browser', 'server'])
def test_turn_off_revokes_delivery_first_and_finishes_on_the_next_check(push_panel, push, fails_at):
    context, page, panel = push_panel
    sent = commands(context)
    panel.get_by_role('button', name='Turn on', exact=True).click()
    expect(panel.get_by_text('Alerts on', exact=True)).to_be_visible()
    stop = panel.get_by_role('button', name='Turn off', exact=True)
    if fails_at == 'browser':
        page.evaluate("sessionStorage.setItem('test.push.failure', 'unsubscribe')")
        with holding(page) as held:
            held.hold('**/api/commands')
            with page.expect_request(lambda r: r.url.endswith('/api/commands') and r.post_data_json['kind'] == 'push.unsubscribe'):
                stop.click()
            expect(panel.get_by_text('Turning off alerts on this device…', exact=True)).to_be_visible()
            expect(stop).to_have_count(0)
            assert pushed(page)['endpoint']
            held.release('**/api/commands')
    else:
        _refuse_push_write(page, 'push.unsubscribe')
        stop.click()
    expect(panel.get_by_role('alert').get_by_text('Couldn’t turn off alerts on this device.', exact=True)).to_be_visible()
    expect(panel.get_by_text('Alerts may still arrive on this device', exact=True)).to_be_visible()
    expect(stop).to_be_visible()
    assert pushed(page)['endpoint']
    assert len(sent('push.unsubscribe')) == 1
    assert push.get('staff', '/api/me/push')['installations'][0]['state'] == ('revoked' if fails_at == 'browser' else 'enabled')
    page.evaluate("sessionStorage.removeItem('test.push.failure')")
    page.unroute('**/api/commands')
    if fails_at == 'browser':
        # The previous revoke already succeeded. Cleanup can finish with the status endpoint unavailable.
        page.route('**/api/me/push', lambda route: route.fulfill(status=403, json={'error': {
            'code': 'NOT_AVAILABLE', 'message': 'Unavailable for the test.'}}))
    page.reload()
    expect_loaded(page, 'home')
    if fails_at == 'browser':
        page.wait_for_function("() => JSON.parse(localStorage.getItem('test.push')).endpoint === null")
        page.unroute('**/api/me/push')
    _account(page, 'Notifications')
    expect(panel.get_by_text('Alerts off', exact=True)).to_be_visible()
    assert pushed(page)['endpoint'] is None and sent('push.rotate') == []
    assert len(sent('push.unsubscribe')) == (1 if fails_at == 'browser' else 2)
    assert push.get('staff', '/api/me/push')['installations'][0]['state'] == 'revoked'


@pytest.mark.parametrize('alerts_on', [False, True], ids=['no-installation', 'actively-subscribed'])
def test_worker_registration_failure_disables_setup_but_keeps_revocation(browser, push, live_server, alerts_on):
    policy(push)
    context, page = sign_in(browser, live_server, 'staff', viewport=PHONE, phone_notice=True, service_workers='allow')
    try:
        if alerts_on:
            context.add_init_script(MOCK_PUSH)
            page.reload()
            expect_loaded(page, 'home')
            _account(page, 'Notifications')
            _device(page).get_by_role('button', name='Turn on', exact=True).click()
            expect(_device(page).get_by_text('Alerts on', exact=True)).to_be_visible()
        context.add_init_script('''(() => {
            const fail = async () => { throw new DOMException('Refused for the test', 'SecurityError'); };
            ServiceWorkerContainer.prototype.register = fail;
            ServiceWorkerContainer.prototype.getRegistration = fail;
        })();''')
        page.reload()
        expect_loaded(page, 'home')
        _offer_install(page)
        expect(page.locator('.app-offer')).to_have_count(0)
        page.get_by_role('button', name=re.compile('^Account menu, ')).click()
        expect(page.get_by_role('menuitem', name='Install app', exact=True)).to_have_count(0)
        page.get_by_role('menuitem', name='Notifications', exact=True).click()
        panel = _device(page)
        device = panel.get_by_role('region', name='This device')
        registration_note = device.get_by_text(
            'Couldn’t set up alerts or Add to Home Screen in this browser. Reload to try again.', exact=True)
        expect(registration_note).to_be_visible()
        expect(device.get_by_role('listitem')).to_be_visible()
        expect(panel.get_by_role('button', name='Turn on', exact=True)).to_have_count(0)
        stop = device.get_by_role('button', name='Turn off', exact=True)
        if alerts_on:
            _refuse_push_write(page, 'push.unsubscribe')
            stop.click()
            expect(device.get_by_text('Couldn’t turn off alerts on this device.', exact=True)).to_be_visible()
            expect(registration_note).to_be_visible()
            expect(stop).to_be_visible()
            assert push.get('staff', '/api/me/push')['installations'][0]['state'] == 'enabled'
            page.unroute('**/api/commands')
            with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.ok):
                stop.click()
            assert push.get('staff', '/api/me/push')['installations'][0]['state'] == 'revoked'
            expect(device.get_by_text('Couldn’t turn off alerts on this device.', exact=True)).to_be_visible()
        else:
            expect(stop).to_have_count(0)
    finally:
        context.close()


def test_my_notifications_save_and_survive_reload_and_two_cannot_be_turned_off(browser, h, live_server):
    policy(h)
    department_email(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        sent = commands(context)
        _account(page, 'Notifications')
        panel = _device(page)
        # D28: Can't make it stays an alert (email may be added); the server lists only this person's events.
        required = panel.get_by_role('combobox', name="Can’t make it reported", exact=True)
        expect(required.locator('option')).to_have_text(['Alert and email', 'Alert'])
        expect(panel.get_by_role('heading', name='Needs my decision', exact=True)).to_be_visible()
        # D35: department email is set up, so each event offers email.
        published = panel.get_by_role('combobox', name='Rota published', exact=True)
        expect(published.locator('option')).to_have_text(['Alert and email', 'Alert', 'Email', 'Inbox only'])
        published.select_option('email')
        expect(page.get_by_text('Rota published: Email.')).to_be_visible()
        [saved] = sent('notification.preferences.update')
        assert saved['event_overrides']['publication'] == {'push': 'off', 'email': 'on'} and saved['expected_revision'] == 1
        assert saved['detail'] is None, 'an event change leaves the lock-screen level as it was (inherited)'
        # The lock screen: the department allows up to Event and date; a person may choose less.
        panel.get_by_role('radio', name='Generic', exact=True).click()
        expect(page.get_by_text('On the lock screen: Generic.')).to_be_visible()
        assert sent('notification.preferences.update')[-1]['detail'] == 'generic'
        page.reload()
        expect_loaded(page, 'home')
        _account(page, 'Notifications')
        panel = _device(page)
        expect(panel.get_by_role('combobox', name='Rota published', exact=True)).to_have_value('email')
        expect(panel.get_by_role('radio', name='Generic', exact=True)).to_have_attribute('aria-checked', 'true')
        # Undo puts the previous version back (a new version on the server).
        panel.get_by_role('combobox', name='Rota published', exact=True).select_option('alert')
        toast = page.locator('#toast-tray .toast', has_text='Rota published: Alert.')
        toast.get_by_role('button', name='Undo', exact=True).click()
        expect(page.get_by_text('Undone.', exact=True)).to_be_visible()
        expect(panel.get_by_role('combobox', name='Rota published', exact=True)).to_have_value('email')
    finally:
        context.close()
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).email_settings = {}
    context, page = sign_in(browser, live_server, 'staff')
    try:
        _account(page, 'Notifications')
        panel = _device(page)
        expect(panel.locator('li', has_text='A duty of mine changed').get_by_text('Alert', exact=True)).to_be_visible()
        expect(panel.locator('li', has_text='A duty of mine changed').locator('select')).to_have_count(0)
        expect(panel.get_by_role('heading', name='Needs my decision')).to_have_count(0)
        # D35: no department email, no email choice.
        expect(panel.get_by_role('combobox', name='Rota published', exact=True).locator('option')).to_have_text(['Alert', 'Inbox only'])
    finally:
        context.close()


def test_other_devices_fill_through_revoked_pages_and_remove_from_show_more(browser, h, live_server):
    first = datetime(2025, 1, 1, tzinfo=timezone.utc)
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all(m.PushInstallation(department_id=h.seed['department_id'], identity_id=h.seed['identities']['staff'],
                   installation_hint=f'test-device-{n}', label=f'Device {n}', created_at=first - timedelta(minutes=n),
                   state='revoked' if 0 < n < 100 else 'enabled') for n in range(202))
    context, page = sign_in(browser, live_server, 'staff')
    try:
        _account(page, 'Notifications')
        others = _device(page).get_by_role('region', name='Other devices')
        expect(others.get_by_role('listitem')).to_have_count(101)
        expect(others.get_by_text('Device 99', exact=True)).to_have_count(0)
        expect(others.get_by_text('Device 199', exact=True)).to_be_visible()
        expect(others.get_by_text('Device 201', exact=True)).to_have_count(0)
        others.get_by_role('button', name='Show more', exact=True).click()
        expect(others.get_by_role('listitem')).to_have_count(103)
        row = others.get_by_role('listitem').filter(has=page.get_by_text('Device 201', exact=True))
        row.get_by_role('button', name='Remove', exact=True).click()
        row.get_by_role('button', name='Remove?', exact=True).click()
        expect(row).to_have_count(0)
        expect(others.get_by_role('listitem')).to_have_count(102)
        expect(others.get_by_text('Device 200', exact=True)).to_be_visible()
        expect(others.get_by_role('button', name='Show more', exact=True)).to_have_count(0)
        last = h.get('staff', '/api/me/push?offset=200')['installations']
        assert [(i['label'], i['state']) for i in last] == [('Device 200', 'enabled'), ('Device 201', 'revoked')]
    finally:
        context.close()


def test_admin_sets_the_department_policy_with_a_reason_history_and_undo(browser, h, live_server):
    context, page = sign_in(browser, live_server, 'admin')
    try:
        sent = commands(context)
        open_config(page, 'Notifications')
        pane = page.locator('.config-pane')
        switch = pane.get_by_role('switch', name='Alerts on phones and computers')
        expect(switch).not_to_be_checked()  # off until an admin turns it on
        expect(pane.get_by_text('Not ready · the server has no sender key yet')).to_be_visible()
        expect(pane.get_by_role('columnheader', name='Email')).to_have_count(0)  # D35: no department email
        expect(pane.get_by_role('cell', name='People with the Coordinator role', exact=True)).to_be_visible()  # who hears it, from the server
        required = pane.get_by_role('combobox', name='Alert for A duty of mine changed', exact=True)
        expect(required.locator('option')).to_have_text(['On', 'Urgent'])  # D28: never Off
        switch.check()
        pane.get_by_role('combobox', name='Alert for Swap or give-away', exact=True).select_option('urgent')
        pane.get_by_role('combobox', name='Alert for Rota review', exact=True).select_option('off')
        pane.locator('.lvl-card', has_text='Event and date').click()
        pane.get_by_role('button', name='Save…').click()
        dialog = page.get_by_role('dialog', name='Save notifications')
        for change in ('Alerts on phones and computers: Off → On', 'Swap or give-away · Alert: On → Urgent',
                       'Rota review · Alert: On → Off', 'On the lock screen: Generic → Event and date'):
            expect(dialog.get_by_text(change)).to_be_visible()
        dialog.get_by_label('Reason').fill('Pilot alerts for the department')
        dialog.get_by_role('button', name='Save').click()
        expect(page.get_by_text('Notifications saved.')).to_be_visible()
        [saved] = sent('notification.policy.update')
        assert saved['push_enabled'] is True and saved['lock_screen_detail'] == 'event_date' and saved['expected_revision'] == 1
        assert (saved['event_defaults']['swap']['push'], saved['event_defaults']['swap']['urgency']) == ('on', 'high')
        assert saved['event_defaults']['review']['push'] == 'off' and saved['event_defaults']['duty_changed']['push'] == 'on'
        assert {'retry', 'delivery'} <= set(saved) and saved['reason'] == 'Pilot alerts for the department'
        current = h.get('admin', '/api/me/push')
        assert current['enabled'] and current['policy']['events']['swap']['push'] == 'on' and current['policy']['lock_screen_detail'] == 'event_date'
        # A later change made elsewhere; after reload, Undo last change brings the saved version back.
        policy(h, revision=current['policy_revision'], lock_screen_detail='generic', reason='Back to generic')
        page.reload()
        expect_loaded(page, 'configuration')
        expect(pane.locator('.lvl-card.on')).to_contain_text('Generic')
        pane.get_by_role('button', name='History', exact=True).click()
        history = page.get_by_role('region', name='Settings history')
        expect(history.locator('.sh-item').filter(has_text='Pilot alerts for the department')).to_be_visible()
        history.get_by_role('button', name='Close panel').click()
        pane.get_by_role('button', name='Undo last change', exact=True).click()
        dialog = page.get_by_role('dialog', name='Undo the last notifications change')
        dialog.get_by_label('Reason').fill('Generic was a mistake')
        dialog.get_by_role('button', name='Undo', exact=True).click()
        expect(page.get_by_text('Last notifications change undone.')).to_be_visible()
        expect(pane.locator('.lvl-card.on')).to_contain_text('Event and date')
        expect(pane.get_by_role('combobox', name='Alert for Swap or give-away', exact=True)).to_have_value('urgent')
    finally:
        context.close()
    department_email(h)
    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_config(page, 'Notifications')
        expect(page.locator('.config-pane').get_by_role('columnheader', name='Email')).to_be_visible()  # D35
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'configuration')
        expect(page.locator('.config-nav [data-section=notifications]')).to_have_count(0)
    finally:
        context.close()


def test_admin_turns_an_events_email_on_with_reload_and_undo(browser, h, live_server):
    department_email(h)
    # An event nobody chose for ('inherit') sends no email (pwa.channel_allowed).
    sends = lambda: {k for k, v in h.get('admin', '/api/me/push')['policy']['events'].items() if v['email'] == 'on'}
    assert not sends()
    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_config(page, 'Notifications')
        published = page.get_by_role('switch', name='Email for Rota published', exact=True)
        swap = page.get_by_role('switch', name='Email for Swap or give-away', exact=True)
        expect(published).not_to_be_checked()
        published.check()
        page.get_by_role('button', name='Save…', exact=True).click()
        dialog = page.get_by_role('dialog', name='Save notifications')
        expect(dialog.get_by_role('listitem')).to_have_text(['Rota published · Email: Off → On'])  # nothing else changes
        dialog.get_by_label('Reason').fill('People asked for the rota by email')
        dialog.get_by_role('button', name='Save', exact=True).click()
        expect(page.get_by_text('Notifications saved.')).to_be_visible()
        assert sends() == {'publication'}

        page.reload()
        expect_loaded(page, 'configuration')
        expect(published).to_be_checked()
        expect(swap).not_to_be_checked()
        page.get_by_role('button', name='Undo last change', exact=True).click()
        dialog = page.get_by_role('dialog', name='Undo the last notifications change')
        dialog.get_by_label('Reason').fill('One message is enough')
        dialog.get_by_role('button', name='Undo', exact=True).click()
        expect(page.get_by_text('Last notifications change undone.')).to_be_visible()
        expect(published).not_to_be_checked()
        assert not sends()
    finally:
        context.close()


SILENT = 'Push delivery is off for this server, so no alerts reach phones or computers, desktop alerts in an open tab included.'
WIDE = 'Applies to every department on this server at once.'


def _operator_reads(context):
    """Every request this browser sends to the operator-only settings endpoints."""
    reads = []
    context.on('request', lambda r: reads.append(r.url) if '/api/operator/' in r.url else None)
    return reads


def _delivery(page):
    section = page.locator('#main section', has=page.get_by_role('heading', name='System delivery'))
    return (section, section.get_by_role('switch', name='System push delivery'), section.get_by_role('switch', name='Pause calendar feeds'),
            section.get_by_role('button', name='Save…'), section.get_by_role('button', name='Undo last change'))


def _confirm(page, title, reason, label):
    """The shared armed confirmation: a required reason, then the same button twice."""
    dialog = page.get_by_role('dialog', name=title)
    dialog.get_by_label('Reason').fill(reason)
    dialog.get_by_role('button', name=label, exact=True).click()
    dialog.get_by_role('button', name=f'Confirm {label.lower()}?').click()


def test_operator_alone_saves_and_undoes_only_the_delivery_switches_with_impact_reason_and_stale_refusal(browser, h, live_server):
    """System › Delivery (#system/delivery, after Operations): the installation operator, with no admin role, reaches it
    from the tabs and by link. Save and Undo show the installation-wide impact before a required reason and the armed
    confirmation; each write sends only the switches over the stored values, at the read revision."""
    h.command('operator', 'pwa.system.update', {**s.PwaSystemSettings(batch_size=25).model_dump(), 'reason': 'Smaller batches'}, revision=1)
    context, page = sign_in(browser, live_server, 'operator')
    try:
        sent = commands(context)
        navigate(page, 'system/operations')
        tabs = page.get_by_role('tablist').get_by_role('tab')
        names = tabs.all_inner_texts()
        assert names[names.index('Operations') + 1] == 'Delivery'
        tabs.filter(has_text='Delivery').click()
        expect_loaded(page, 'system/delivery')
        section, delivery, feeds, save, undo = _delivery(page)
        expect(section.get_by_text(WIDE, exact=True)).to_be_visible()  # in the page, not only the lifted header
        expect(delivery).not_to_be_checked()
        expect(feeds).not_to_be_checked()
        expect(section.locator('.notice.info', has_text=SILENT)).to_be_visible()
        expect(save).to_be_disabled()
        delivery.check()
        expect(save).to_be_enabled()
        delivery.uncheck()
        expect(save).to_be_disabled()  # back as stored: nothing changed
        delivery.check()
        feeds.check()
        save.click()
        dialog = page.get_by_role('dialog', name='Save delivery settings')
        for line in ('System push delivery: Off → On', 'Pause calendar feeds: Off → On', WIDE,
                     'Subscribed calendars stop getting updates until feeds resume; links are kept.'):
            expect(dialog.get_by_text(line)).to_be_visible()
        dialog.get_by_role('button', name='Save', exact=True).click()
        expect(dialog.get_by_label('Reason')).to_be_focused()  # the reason is required
        assert sent('pwa.system.update') == []
        _confirm(page, 'Save delivery settings', 'Start the alert pilot', 'Save')
        expect(page.get_by_text('Delivery settings saved.')).to_be_visible()
        [saved] = sent('pwa.system.update')
        assert (saved['enabled'], saved['calendar_feeds_enabled'], saved['batch_size'], saved['expected_revision']) == (True, False, 25, 2)
        expect(section.locator('.notice.info', has_text=SILENT)).to_have_count(0)
        expect(save).to_be_disabled()
        undo.click()
        dialog = page.get_by_role('dialog', name='Undo the last delivery change')
        for line in ('System push delivery: On → Off', 'Pause calendar feeds: On → Off', WIDE, SILENT):
            expect(dialog.get_by_text(line)).to_be_visible()
        _confirm(page, 'Undo the last delivery change', 'Pilot postponed', 'Undo')
        expect(page.get_by_text('Last delivery change undone.')).to_be_visible()
        expect(delivery).not_to_be_checked()
        stored = h.get('operator', '/api/operator/pwa')
        assert (stored['revision'], stored['settings']['enabled'], stored['settings']['calendar_feeds_enabled'], stored['settings']['batch_size']) == (4, False, True, 25)
        assert sent('pwa.system.update')[-1]['expected_revision'] == 3
        # The latest change elsewhere moved no switch: Undo here has nothing to put back.
        h.command('operator', 'pwa.system.update', {**stored['settings'], 'batch_size': 30, 'reason': 'Larger batches'}, revision=4)
        page.reload()
        expect_loaded(page, 'system/delivery')
        section, delivery, feeds, save, undo = _delivery(page)
        expect(undo).to_be_disabled()
        # Changed elsewhere while the form is open: the save is refused and says so; nothing is overwritten.
        h.command('operator', 'pwa.system.update', {**stored['settings'], 'batch_size': 30, 'calendar_feeds_enabled': False,
                  'reason': 'Paused from the API'}, revision=5)
        delivery.check()
        save.click()
        _confirm(page, 'Save delivery settings', 'Try again', 'Save')
        expect(page.locator('#main').get_by_text('Someone else changed the delivery settings')).to_be_visible()
        after = h.get('operator', '/api/operator/pwa')['settings']
        assert (after['enabled'], after['batch_size']) == (False, 30)
        # A Reload that fails keeps the unsaved switches; one that works shows the stored state.
        page.route('**/api/operator/pwa*', lambda route: route.fulfill(status=503, json={'error': {'code': 'UNAVAILABLE', 'message': 'Try again'}}))
        page.locator('#main').get_by_role('button', name='Reload', exact=True).click()
        expect(delivery).to_be_checked()
        expect(save).to_be_enabled()
        page.unroute('**/api/operator/pwa*')
        page.locator('#main').get_by_role('button', name='Reload', exact=True).click()
        expect(delivery).not_to_be_checked()
        expect(feeds).to_be_checked()
        expect(save).to_be_disabled()
        # The operator holds no department policy: Configuration › Notifications is not theirs.
        navigate(page, 'configuration')
        expect(page.locator('.config-nav [data-section=notifications]')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('role', ['admin', 'auditor', 'staff'])
def test_system_delivery_is_restricted_without_the_operator_role_and_reads_nothing(browser, h, live_server, role):
    context, page = sign_in(browser, live_server, role)
    try:
        reads = _operator_reads(context)
        if role != 'staff':
            navigate(page, 'system')
            expect(page.get_by_role('tablist').get_by_role('tab', name='Delivery')).to_have_count(0)
        page.evaluate("location.hash = '#system/delivery'")
        expect(page.locator('#main[data-loaded-view=restricted]')).to_be_visible()
        expect(page.locator('#main')).to_contain_text('Restricted page')
        expect(page.get_by_role('heading', name='System delivery')).to_have_count(0)
        assert reads == []
    finally:
        context.close()


def test_admin_and_operator_roles_stay_separate_on_one_account(browser, h, live_server):
    """Configuration › Notifications keeps the department policy (no server switches); System › Delivery keeps them."""
    from datetime import date
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed['identities']['admin'], department_id=h.seed['department_id'],
                             role=s.SYSTEM_ROLES[0], starts_on=date(2020, 1, 1)))
    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_config(page, 'Notifications')
        pane = page.locator('.config-pane')
        expect(pane.get_by_role('switch', name='Alerts on phones and computers')).to_be_visible()
        expect(pane.get_by_text('Not ready · alerts are off for this server')).to_have_count(0)  # no sender key comes first
        expect(pane.get_by_role('heading', name='System delivery')).to_have_count(0)
        navigate(page, 'system/delivery')
        section, delivery, *_ = _delivery(page)
        expect(delivery).to_be_visible()
        expect(page.get_by_role('switch', name='Alerts on phones and computers')).to_have_count(0)
    finally:
        context.close()


DEPARTMENT_OFF = 'Your department hasn’t turned alerts on · updates appear in your Inbox'
SERVER_OFF = 'Alerts are off for this server · updates appear in your Inbox'


@pytest.mark.parametrize(('server', 'department', 'says'), [
    (False, False, DEPARTMENT_OFF), (True, False, DEPARTMENT_OFF), (False, True, SERVER_OFF), (True, True, None),
], ids=['both-off', 'department-off', 'server-off', 'both-on'])
def test_this_device_says_each_off_switch_plainly_with_no_button(browser, h, live_server, server, department, says):
    """SKvgw: an off switch is said plainly, with no button or notice, even with desktop permission granted; with both
    on and no sender key yet (not configured), the computer keeps its own tab-alert choice."""
    if server:
        h.command('operator', 'pwa.system.update', {'enabled': True, 'reason': 'Server push on'}, revision=1)
    if department:
        policy(h)
    context, page = sign_in(browser, live_server, 'staff')
    try:
        context.grant_permissions(['notifications'], origin=live_server)
        _account(page, 'Notifications')
        panel = _device(page)
        expect(panel.locator('.notice.info')).to_have_count(0)
        if says:
            expect(panel.get_by_text(says, exact=True)).to_be_visible()
            expect(panel.get_by_role('button', name=re.compile('^Turn (on|off)$'))).to_have_count(0)
            expect(panel.locator('.np-steps')).to_have_count(0)
        else:
            expect(panel.get_by_role('button', name='Turn on', exact=True)).to_be_visible()
            expect(panel.get_by_text(DEPARTMENT_OFF)).to_have_count(0)
            expect(panel.get_by_text(SERVER_OFF)).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('server', [True, False], ids=['server-on', 'server-off'])
def test_an_older_server_reply_without_the_server_switch_never_claims_it_is_off(browser, h, live_server, server):
    if server:
        h.command('operator', 'pwa.system.update', {'enabled': True, 'reason': 'Server push on'}, revision=1)
    policy(h)
    context, page = sign_in(browser, live_server, 'staff')
    try:
        context.grant_permissions(['notifications'], origin=live_server)

        asked, older = [], []
        page.on('request', lambda r: asked.append(r) if '/api/me/push' in r.url and r.method == 'GET' else None)

        def legacy(route):
            reply = route_fetch(route)
            body = reply.json()
            body.pop('system_enabled', None)
            older.append(route)
            route.fulfill(response=reply, json=body)
        page.route('**/api/me/push*', legacy)
        _account(page, 'Notifications')
        panel = _device(page)
        reads_settled(page)
        assert older and len(older) == len(asked), 'every answer the page has is the older server\'s'
        if server:
            expect(panel.get_by_text(SERVER_OFF)).to_have_count(0)
            expect(panel.get_by_role('button', name='Turn on', exact=True)).to_be_visible()
        else:  # readiness still says so
            expect(panel.get_by_text(SERVER_OFF, exact=True)).to_be_visible()
    finally:
        context.close()


def test_cant_make_it_offers_alerts_for_when_it_is_covered(browser, push, live_server):
    """P3 after-cant-make-it: asked again only in context (even after Not now on Home); the report keeps its own Undo."""
    from .test_browser_fe_c4 import my_duties
    my_duties(push)
    policy(push)
    context, page = sign_in(browser, live_server, 'staff', viewport=PHONE, phone_notice=True, service_workers='allow')
    try:
        sent = commands(context)
        context.add_init_script(MOCK_PUSH)
        page.reload()
        expect_loaded(page, 'home')
        page.locator('.app-offer[data-offer=alerts]').get_by_role('button', name='Not now', exact=True).click()
        page.locator('#main .home-hero').get_by_role('button', name=ABSENCE_REPORT_LABEL, exact=True).click()
        page.get_by_role('dialog', name=ABSENCE_REPORT_LABEL + '?').get_by_role('button', name='Tell the coordinator').click()
        offer = page.locator('#toast-tray .toast', has_text='Alert when it’s covered?')
        expect(offer.get_by_role('button', name='Turn on', exact=True)).to_be_visible()
        expect(page.locator('#toast-tray .toast').get_by_role('button', name='Undo', exact=True)).to_be_visible()
        assert not pushed(page).get('asked'), 'the question waits for the tap'
        offer.get_by_role('button', name='Turn on', exact=True).click()
        expect(page.get_by_text(re.compile('^Alerts are on for this '))).to_be_visible()
        assert pushed(page)['asked'] == 1 and len(sent('push.subscribe')) == 1
    finally:
        context.close()


@pytest.mark.usefixtures('branding_editor')
def test_admin_chooses_the_icon_background_and_a_name_change_keeps_it(browser, h, live_server):
    """P7: the icon background is a branding version with a reason; saving the name later never resets it."""
    context, page = sign_in(browser, live_server, 'admin')
    try:
        sent = commands(context)
        navigate(page, 'configuration/name-and-logo')
        panel = page.locator('.brand-settings')
        group = panel.get_by_role('radiogroup', name='Icon background')
        expect(group.get_by_role('radio', name='White', exact=True)).to_have_attribute('aria-checked', 'true')
        group.get_by_role('radio', name='Dark', exact=True).click()
        assert sent('branding.update') == []  # nothing is sent before Save
        panel.get_by_role('button', name='Save settings', exact=True).click()
        dialog = page.get_by_role('dialog', name='Save name and logo', exact=True)
        expect(dialog).to_contain_text('Icon background: White → Dark')
        dialog.get_by_label('Reason').fill('A dark icon for the pilot')
        dialog.get_by_role('button', name='Save settings', exact=True).click()
        expect(dialog).to_have_count(0)  # open, over the page, until the saved name and logo are drawn
        expect(page.get_by_text('Name and logo saved.')).to_be_visible()
        expect(panel.get_by_role('radiogroup', name='Icon background').get_by_role('radio', name='Dark', exact=True)).to_have_attribute('aria-checked', 'true')
        [chosen] = sent('branding.update')
        assert chosen['icon_background'] == '#16191b' and chosen['app_name'] == s.BRANDING_DEFAULTS['app_name']
        panel.get_by_label('Short name', exact=True).fill('Rota pilot')
        panel.get_by_role('button', name='Save settings', exact=True).click()
        dialog.get_by_label('Reason').fill('Pilot name')
        dialog.get_by_role('button', name='Save settings', exact=True).click()
        expect(dialog).to_have_count(0)
        settings = h.get('admin', '/api/admin/branding')['settings']
        assert (settings['short_name'], settings['icon_background']) == ('Rota pilot', '#16191b')
    finally:
        context.close()


@pytest.mark.parametrize('viewport', [{'width': 1440, 'height': 900}, PHONE], ids=['desktop', 'phone'])
def test_events_table_reflows_without_sideways_scroll_or_clipped_alert_select(browser, h, live_server, viewport):
    """S-31: Configuration > Notifications Events table never requires sideways scroll and keeps every Alert select
    fully inside the panel and viewport at 1440 px and 390 px, even with the Email column visible."""
    department_email(h)
    context, page = sign_in(browser, live_server, 'admin', viewport=viewport)
    try:
        navigate(page, 'configuration/notifications')
        panel = page.locator('.config-pane[data-kind=notifications] .dn-panel').filter(
            has=page.get_by_role('heading', name='Events', exact=True))
        expect(panel.locator('table.dn-table')).to_be_visible()
        metrics = panel.evaluate("""p => {
            const pr = p.getBoundingClientRect();
            const scroller = p.querySelector('.table-scroll');
            const selects = [...p.querySelectorAll('.dn-table select')].map(s => {
                const r = s.getBoundingClientRect();
                return {
                    label: s.getAttribute('aria-label'),
                    left: r.left, right: r.right, width: r.width,
                    clipped: r.left < pr.left - 1 || r.right > pr.right + 1 || r.right > innerWidth + 1,
                    textCut: s.scrollWidth > s.clientWidth + 1,
                };
            });
            return {
                panelRight: pr.right,
                scrollerOverflow: scroller ? scroller.scrollWidth - scroller.clientWidth : 0,
                pageOverflow: document.documentElement.scrollWidth - innerWidth,
                selects,
            };
        }""")
        assert metrics['selects'], 'Events table must render Alert selects'
        assert metrics['scrollerOverflow'] <= 1, metrics
        assert metrics['pageOverflow'] <= 1, metrics
        assert not [s for s in metrics['selects'] if s['clipped'] or s['textCut']], metrics
    finally:
        context.close()
