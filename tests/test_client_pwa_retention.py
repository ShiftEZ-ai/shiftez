"""PWA Home offers release detached rows before a delayed status read can redraw them."""

import json
import subprocess

from .test_client_home_rota_strip import HOME_DOM


def test_detached_pwa_offer_row_is_not_redrawn_by_a_late_status_reply(client_modules):
    script = (
        HOME_DOM
        + r"""
Object.defineProperty(globalThis, 'navigator', { configurable: true, value: {
  userAgent: 'Mozilla/5.0 (Linux; Android 15) Chrome/131.0.0.0 Mobile',
  platform: 'Linux', maxTouchPoints: 0, serviceWorker: {},
} });
globalThis.PushManager = function PushManager() {};
globalThis.Notification = { permission: 'default' };
const matches = N.prototype.matches;
N.prototype.matches = function (selector) {
  return selector === '[data-offer=install]' ? this.dataset.offer === 'install' : matches.call(this, selector);
};
const pwa = await import("""
        + json.dumps((client_modules / 'pwa.js').as_uri() + '?detached-row=1')
        + r""");
const status = {
  readiness: 'ready', enabled: true, public_key: 'BTestKey', key_id: 'k1', installations: [],
  policy: { push_enabled: true, lock_screen_detail: 'event', event_defaults: {}, revision: 1, events: {} },
  preferences: { revision: 1, events: [], event_channels: {}, detail: null, detail_cap: 'event', email_configured: false },
};
let release;
const waiting = new Promise(resolve => { release = resolve; });
globalThis.fetch = url => String(url).startsWith('/api/me/push')
  ? waiting
  : Promise.resolve(new Response('{}', { status: 200 }));
const prompt = new Event('beforeinstallprompt');
prompt.preventDefault = () => {};
prompt.prompt = async () => {};
prompt.userChoice = Promise.resolve({ outcome: 'dismissed' });
window.dispatchEvent(prompt);
const host = document.createElement('div');
document.body.append(host);
const slot = pwa.offerRow();
host.append(slot);
await Promise.resolve();
const before = slot.textContent;
host.remove();
window.dispatchEvent(new Event('appinstalled'));
release(new Response(JSON.stringify(status), { status: 200, headers: { 'Content-Type': 'application/json' } }));
for (let i = 0; i < 6; i++) await new Promise(resolve => setImmediate(resolve));
console.log(JSON.stringify({ before, after: slot.textContent, connected: slot.isConnected }));
"""
    )
    result = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    got = json.loads(result.stdout)
    assert 'An icon on your Home Screen' in got['before']
    assert got['after'] == got['before']
    assert got['connected'] is False


def test_install_prompt_status_cannot_overwrite_new_alert_offer(client_modules):
    script = (
        HOME_DOM
        + r"""
Object.defineProperty(globalThis, 'navigator', { configurable: true, value: {
  userAgent: 'Mozilla/5.0 (Linux; Android 15) Chrome/131.0.0.0 Mobile',
  platform: 'Linux', maxTouchPoints: 0, serviceWorker: {},
} });
globalThis.PushManager = function PushManager() {};
globalThis.Notification = { permission: 'default' };
const matches = N.prototype.matches;
N.prototype.matches = function (selector) {
  return selector === '[data-offer=install]' ? this.dataset.offer === 'install' : matches.call(this, selector);
};
const pwa = await import("""
        + json.dumps((client_modules / 'pwa.js').as_uri() + '?ordering=1')
        + r""");
const status = {
  readiness: 'ready', enabled: true, public_key: 'BTestKey', key_id: 'k1', installations: [],
  policy: { push_enabled: true, lock_screen_detail: 'event', event_defaults: {}, revision: 1, events: {} },
  preferences: { revision: 1, events: [], event_channels: {}, detail: null, detail_cap: 'event', email_configured: false },
};
let releaseInstall;
const installReply = new Promise(resolve => { releaseInstall = resolve; });
let releaseAlert;
const alertReply = new Promise(resolve => { releaseAlert = resolve; });
let requests = 0;
globalThis.fetch = url => {
  if (!String(url).startsWith('/api/me/push')) return Promise.resolve(new Response('{}', { status: 200 }));
  requests++;
  return requests === 1 ? installReply : alertReply;
};
const prompt = new Event('beforeinstallprompt');
prompt.preventDefault = () => {};
prompt.prompt = async () => {};
prompt.userChoice = Promise.resolve({ outcome: 'dismissed' });
window.dispatchEvent(prompt);
const host = document.createElement('div');
document.body.append(host);
const slot = pwa.offerRow();
host.append(slot);
await Promise.resolve();
assert.match(slot.textContent, /An icon on your Home Screen/);
window.dispatchEvent(new Event('appinstalled'));
pwa.forgetPushStatus();
window.dispatchEvent(new Event('appinstalled'));
releaseInstall(new Response(JSON.stringify(status), { status: 200, headers: { 'Content-Type': 'application/json' } }));
for (let i = 0; i < 6; i++) await new Promise(resolve => setImmediate(resolve));
assert.equal(slot.textContent, '');
releaseAlert(new Response(JSON.stringify(status), { status: 200, headers: { 'Content-Type': 'application/json' } }));
for (let i = 0; i < 6; i++) await new Promise(resolve => setImmediate(resolve));
assert.match(slot.textContent, /Turn on alerts/);
assert.doesNotMatch(slot.textContent, /Icon and duty alerts/);
"""
    )
    result = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    assert result.stdout == ''


def test_stale_turn_on_resolution_cannot_clear_a_redrawn_offer(client_modules):
    script = (
        HOME_DOM
        + r"""
Object.defineProperty(globalThis, 'navigator', { configurable: true, value: {
  userAgent: 'Mozilla/5.0 (Linux; Android 15) Chrome/131.0.0.0 Mobile',
  platform: 'Linux', maxTouchPoints: 0,
  serviceWorker: {
    addEventListener() {},
    register: async () => ({ pushManager: {
      getSubscription: async () => null,
      subscribe: async () => ({ endpoint: 'https://push.test/sub', expirationTime: null,
        options: { applicationServerKey: new Uint8Array([1, 2, 3]) },
        toJSON: () => ({ endpoint: 'https://push.test/sub', keys: { p256dh: 'p', auth: 'a' }, expirationTime: null })
      }),
    } }),
    ready: Promise.resolve({ pushManager: {
      getSubscription: async () => null,
      subscribe: async () => ({ endpoint: 'https://push.test/sub', expirationTime: null,
        options: { applicationServerKey: new Uint8Array([1, 2, 3]) },
        toJSON: () => ({ endpoint: 'https://push.test/sub', keys: { p256dh: 'p', auth: 'a' }, expirationTime: null })
      }),
    } }),
  },
} });
Object.defineProperty(document, 'readyState', { configurable: true, value: 'complete' });
globalThis.PushManager = function PushManager() {};
globalThis.Notification = { permission: 'default', requestPermission: async () => 'granted' };
const matches = N.prototype.matches;
N.prototype.matches = function (selector) {
  return selector === '[data-offer=install]' ? this.dataset.offer === 'install' : matches.call(this, selector);
};
const pwa = await import("""
        + json.dumps((client_modules / 'pwa.js').as_uri() + '?stale-turn-on=1')
        + r""");
const status = {
  readiness: 'ready', enabled: true, public_key: 'AQID', key_id: 'k1', installations: [],
  policy: { push_enabled: true, lock_screen_detail: 'event', event_defaults: {}, revision: 1, events: {} },
  preferences: { revision: 1, events: [], event_channels: {}, detail: null, detail_cap: 'event', email_configured: false },
};
let releaseCommand;
const commandReply = new Promise(resolve => { releaseCommand = resolve; });
globalThis.fetch = url => String(url).startsWith('/api/me/push')
  ? Promise.resolve(new Response(JSON.stringify(status), { status: 200, headers: { 'Content-Type': 'application/json' } }))
  : commandReply;
pwa.startWorker(() => {}, () => {});
const host = document.createElement('div');
document.body.append(host);
const slot = pwa.offerRow();
host.append(slot);
for (let i = 0; i < 6; i++) await new Promise(resolve => setImmediate(resolve));
const turn = slot.querySelectorAll('button').find(button => button.textContent === 'Turn on');
assert.ok(turn, slot.textContent);
turn.click();
window.dispatchEvent(new Event('appinstalled'));
assert.match(slot.textContent, /Turn on alerts/);
releaseCommand(new Response(JSON.stringify({ installation_id: 'i1', revision: 1 }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
for (let i = 0; i < 8; i++) await new Promise(resolve => setImmediate(resolve));
assert.match(slot.textContent, /Turn on alerts/);
"""
    )
    result = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    assert result.stdout == ''
