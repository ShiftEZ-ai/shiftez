"""Sign-in network failure handling (real compiled api.js and app.js fragments in Node, no browser):
sign-in requests save no rota or department data, so an unreachable server shows a clear sign-in connection message
while preserving typed inputs and re-enabling retry. Real state-mutating writes keep the committed-save warning."""
import json
import re
import subprocess

import pytest


EXPECTED_SIGNIN_MESSAGE = 'Can\u2019t reach the server. Check your connection and try again.'
EXPECTED_WRITE_MESSAGE = 'Connection lost. It may have been saved. Check before you try again.'
EXPECTED_READ_MESSAGE = 'Connection lost. The server could not be reached.'


def _cut(source, pattern):
    found = re.findall(pattern, source, re.S)
    assert len(found) == 1, f'{pattern!r} matched {len(found)} times in the compiled client'
    return found[0]


def _run_node(script):
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=15,
    )
    assert out.returncode == 0, out.stdout + out.stderr
    return json.loads(out.stdout)


@pytest.mark.parametrize(
    'call',
    [
        "api.identify('coordinator')",
        "api.login('coordinator', 'synthetic')",
        "api.oidcDepartments('continuation-1')",
        "api.oidcChoose('continuation-1', 'dept-1')",
        "api.oidcCancel('continuation-1')",
    ],
)
def test_signin_network_failure_uses_unreachable_server_message(client_modules, call):
    api_url = (client_modules / 'api.js').as_uri()
    script = f"""
globalThis.document = {{cookie: 'rota_csrf=synthetic'}};
globalThis.fetch = async () => {{ throw new TypeError('Synthetic offline failure'); }};
const api = await import({json.dumps(api_url)});
const got = await {call}.then(
  () => ({{ok: true}}),
  err => ({{code: err.code, status: err.status, message: err.message}})
);
console.log(JSON.stringify({{got, constant: api.SIGNIN_UNAVAILABLE_MESSAGE}}));
"""
    result = _run_node(script)
    assert result['constant'] == EXPECTED_SIGNIN_MESSAGE
    assert result['got'] == {
        'code': 'SIGNIN_UNAVAILABLE',
        'status': 0,
        'message': EXPECTED_SIGNIN_MESSAGE,
    }
    assert 'save may have committed' not in result['got']['message'].lower()


def test_signin_mfa_proof_is_serialized_for_password_and_oidc(client_modules):
    """Both redemption endpoints carry the factor proof without losing their organisation-bound context."""
    api_url = (client_modules / 'api.js').as_uri()
    script = f"""
globalThis.document = {{cookie: 'rota_csrf=synthetic'}};
const requests = [];
globalThis.fetch = async (path, options = {{}}) => {{
  requests.push({{path: String(path), body: JSON.parse(options.body)}});
  const payload = String(path).startsWith('/auth/oidc/')
    ? {{expires_at: null, display_name: 'Synthetic', return_to: '/#home'}}
    : {{expires_at: null, display_name: 'Synthetic'}};
  return new Response(JSON.stringify(payload), {{status: 200, headers: {{'Content-Type': 'application/json'}}}});
}};
const api = await import({json.dumps(api_url)});
const proof = {{mfa_factor_id: 'factor-1', mfa_code: '123456', mfa_challenge: 'challenge-1'}};
await api.login('staff', 'password', 'department-1', true, proof);
await api.oidcChoose('continuation-1', 'department-1', proof);
console.log(JSON.stringify(requests));
"""
    assert _run_node(script) == [
        {'path': '/auth/login', 'body': {'username': 'staff', 'password': 'password', 'department_id': 'department-1',
                                         'remember_me': True, **{'mfa_factor_id': 'factor-1', 'mfa_code': '123456',
                                                                 'mfa_challenge': 'challenge-1'}}},
        {'path': '/auth/oidc/department', 'body': {'continuation': 'continuation-1', 'department_id': 'department-1',
                                                   **{'mfa_factor_id': 'factor-1', 'mfa_code': '123456',
                                                      'mfa_challenge': 'challenge-1'}}},
    ]


@pytest.mark.parametrize(
    'path,method,expected_code,expected_message',
    [
        ('/api/commands', 'POST', 'NETWORK_UNCERTAIN', EXPECTED_WRITE_MESSAGE),
        ('/api/account/password', 'POST', 'NETWORK_UNCERTAIN', EXPECTED_WRITE_MESSAGE),
        ('/api/account-links/synthetic-token', 'POST', 'NETWORK_UNCERTAIN', EXPECTED_WRITE_MESSAGE),
        ('/api/me', 'GET', 'READ_UNAVAILABLE', EXPECTED_READ_MESSAGE),
        ('/auth/config', 'GET', 'READ_UNAVAILABLE', EXPECTED_READ_MESSAGE),
    ],
)
def test_writes_keep_committed_save_warning_and_reads_keep_read_unavailable(
    client_modules, path, method, expected_code, expected_message
):
    api_url = (client_modules / 'api.js').as_uri()
    script = f"""
globalThis.document = {{cookie: 'rota_csrf=synthetic'}};
globalThis.fetch = async () => {{ throw new TypeError('Synthetic offline failure'); }};
const api = await import({json.dumps(api_url)});
const got = await api.request({json.dumps(path)}, {{method: {json.dumps(method)}}}).then(
  () => ({{ok: true}}),
  err => ({{code: err.code, status: err.status, message: err.message}})
);
console.log(JSON.stringify(got));
"""
    assert _run_node(script) == {
        'code': expected_code,
        'status': 0,
        'message': expected_message,
    }


FORM_HARNESS = r"""
class MockClassList {
  constructor(owner) { this.owner = owner; this.set = new Set(); }
  _sync() { this.owner.className = [...this.set].join(' '); }
  add(...names) { for (const n of names) if (n) this.set.add(n); this._sync(); }
  remove(...names) { for (const n of names) this.set.delete(n); this._sync(); }
  contains(name) { return this.set.has(name); }
}

class MockNode {
  constructor(tag = '#text', value = '') {
    this.tagName = tag === '#text' ? '#text' : String(tag).toUpperCase();
    this.nodeType = tag === '#text' ? 3 : 1;
    this.value = value;
    this.childNodes = [];
    this.attributes = {};
    this.dataset = {};
    this.listeners = new Map();
    this.classList = new MockClassList(this);
    this.className = '';
    this.hidden = false;
    this.disabled = false;
    this.readOnly = false;
    this.required = false;
    this.checked = false;
    this.selected = false;
    this.parentNode = null;
    this.style = {setProperty() {}, removeProperty() {}};
    this.focusCount = 0;
    this.selectCount = 0;
  }
  get parentElement() { return this.parentNode; }
  get isConnected() {
    let cur = this;
    while (cur) { if (cur === root || cur === document.body) return true; cur = cur.parentNode; }
    return false;
  }
  append(...nodes) {
    for (const raw of nodes.flat()) {
      if (raw == null || raw === false) continue;
      const node = typeof raw === 'string' || typeof raw === 'number' ? new MockNode('#text', String(raw)) : raw;
      node.parentNode = this;
      this.childNodes.push(node);
    }
  }
  prepend(node) { this.insertBefore(node, this.childNodes[0]); }
  insertBefore(node, ref) {
    node.parentNode = this;
    const idx = ref ? this.childNodes.indexOf(ref) : -1;
    if (idx >= 0) this.childNodes.splice(idx, 0, node);
    else this.childNodes.push(node);
  }
  replaceChildren(...nodes) {
    for (const child of this.childNodes) child.parentNode = null;
    this.childNodes = [];
    this.append(...nodes);
  }
  remove() {
    if (!this.parentNode) return;
    const idx = this.parentNode.childNodes.indexOf(this);
    if (idx >= 0) this.parentNode.childNodes.splice(idx, 1);
    this.parentNode = null;
  }
  setAttribute(key, value) {
    const str = String(value);
    this.attributes[key] = str;
    if (key === 'id') this.id = str;
    if (key === 'type') this.type = str;
    if (key === 'class') {
      this.classList.set = new Set(str.split(/\s+/).filter(Boolean));
      this.className = str;
    }
  }
  getAttribute(key) { return key in this.attributes ? this.attributes[key] : null; }
  hasAttribute(key) { return key in this.attributes; }
  removeAttribute(key) { delete this.attributes[key]; }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  removeEventListener(type, fn) {
    const list = this.listeners.get(type);
    if (list) this.listeners.set(type, list.filter(x => x !== fn));
  }
  async dispatch(type, event = {}) {
    const payload = {preventDefault() {}, target: this, ...event};
    for (const fn of [...(this.listeners.get(type) || [])]) await fn(payload);
  }
  focus() { this.focusCount++; document.activeElement = this; }
  select() { this.selectCount++; }
  get firstChild() { return this.childNodes[0] ?? null; }
  get children() { return this.childNodes.filter(n => n.nodeType === 1); }
  get textContent() {
    return this.nodeType === 3 ? this.value : this.childNodes.map(n => n.textContent ?? '').join('');
  }
  set textContent(value) { this.replaceChildren(String(value)); }
  _matchesOne(sel) {
    if (sel === 'label') return this.tagName === 'LABEL';
    if (sel === 'form') return this.tagName === 'FORM';
    if (sel === 'form button[type=submit]') return this.tagName === 'BUTTON' && this.type === 'submit';
    if (sel === 'input:not([type=hidden])') return this.tagName === 'INPUT' && this.type !== 'hidden';
    if (sel === '#login-error') return this.id === 'login-error';
    if (sel === '.login-layout') return this.classList.contains('login-layout');
    if (sel === '.login-account button') return this.tagName === 'BUTTON' && !!this.closest('.login-account');
    if (sel === '.login-switch') return this.classList.contains('login-switch');
    if (sel === 'input[autocomplete="username"]') return this.tagName === 'INPUT' && this.getAttribute('autocomplete') === 'username';
    if (sel === '#current-password') return this.id === 'current-password';
    if (sel === 'select') return this.tagName === 'SELECT';
    if (sel === 'button[type=submit]') return this.tagName === 'BUTTON' && this.type === 'submit';
    return false;
  }
  matches(selector) {
    return selector.split(',').some(part => this._matchesOne(part.trim()));
  }
  closest(selector) {
    let cur = this;
    while (cur) {
      if (cur.tagName && (selector === '.login-account' ? cur.classList.contains('login-account') : cur.matches(selector))) return cur;
      cur = cur.parentNode;
    }
    return null;
  }
  querySelectorAll(selector) {
    const out = [];
    const walk = node => {
      for (const child of node.children) {
        if (child.matches(selector)) out.push(child);
        walk(child);
      }
    };
    walk(this);
    return out;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
}

const root = new MockNode('div');
globalThis.Node = MockNode;
globalThis.Element = MockNode;
globalThis.HTMLElement = MockNode;
globalThis.HTMLButtonElement = class extends MockNode {};
globalThis.HTMLAnchorElement = class extends MockNode {};
globalThis.document = {
  cookie: 'rota_csrf=synthetic',
  body: new MockNode('body'),
  documentElement: new MockNode('html'),
  activeElement: null,
  createElement: tag => new MockNode(tag),
  createElementNS: (_ns, tag) => new MockNode(tag),
  createTextNode: value => new MockNode('#text', String(value)),
  addEventListener() {},
  removeEventListener() {},
  querySelector: sel => root.querySelector(sel),
  querySelectorAll: sel => root.querySelectorAll(sel),
};
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
  location: {href: 'https://rota.test/', origin: 'https://rota.test', host: 'rota.test', pathname: '/', hash: '', assign() {}, replace() {}, reload() {}},
  history: {pushState() {}, replaceState() {}},
  matchMedia: () => ({matches: false, addEventListener() {}}),
});
globalThis.location = globalThis.window.location;
globalThis.history = globalThis.window.history;
globalThis.matchMedia = globalThis.window.matchMedia;
globalThis.addEventListener = (...a) => globalThis.window.addEventListener(...a);
globalThis.removeEventListener = (...a) => globalThis.window.removeEventListener(...a);
"""


def test_signin_form_offline_continue_and_submit_preserve_inputs_and_allow_retry(client_modules):
    app_source = (client_modules / 'sign_in.js').read_text(encoding='utf-8')
    show_login_js = _cut(app_source, r'\n(?:export )?(async function showLogin\(.*?\n\})\n')
    choose_dept_js = _cut(app_source, r'\n(async function chooseDepartment\(.*?\n\})\n')
    wrong_origin_js = _cut(app_source, r'\n(function wrongOrigin\(.*?\n\})\n')

    api_url = (client_modules / 'api.js').as_uri()
    dom_url = (client_modules / 'dom.js').as_uri()
    loading_url = (client_modules / 'loading.js').as_uri()

    script = (
        FORM_HARNESS
        + f"""
const api = await import({json.dumps(api_url)});
const dom = await import({json.dumps(dom_url)});
const loading = await import({json.dumps(loading_url)});
const {{ApiError, get, identify, login, oidcDepartments, oidcChoose, oidcCancel, sessionKey}} = api;
const {{el, field, check, select, button, iconButton, note, avatar, announce, readFailed, signedOutCard}} = dom;
const {{busy, working}} = loading;

let offline = false;
let remembered = null;
let booted = 0;
let signinChoice = '';
const takeSigninError = () => '', takePasswordSet = () => false;
const SIGNED_OUT = {{ORGANISATION_PAUSED: 'paused'}}, signOut = () => {{}};
const setTableAccount = () => {{}};
const forgetSession = () => {{}};
const documentTitle = () => {{}};
const brand = () => ({{short_name: 'Test'}});
const rememberedAccount = () => remembered;
const forgetAccount = () => {{ remembered = null; }};
const signingInAs = () => {{}};
const stopSigninRecovery = () => {{}};
const resuming = () => false;
const boot = async () => {{ booted++; }};
const bootFailure = () => {{ throw new Error('unexpected bootFailure'); }};
const writeAddress = () => {{}};
const showResumeDialog = () => {{ throw new Error('unexpected showResumeDialog'); }};
const providerRecoveryLink = () => '/';
const providerRecoveryChannel = () => ({{close() {{}}}});
const resumeAs = async () => {{}};
const host = {{stopResuming() {{}}, deployment: () => null}};

globalThis.fetch = async (path, options = {{}}) => {{
  const endpoint = String(path).split('?')[0];
  if (endpoint === '/auth/config') {{
    return new Response(JSON.stringify({{
      password_login: true,
      institutional_login: false,
      environment: 'test',
      deployment: 'test',
    }}), {{status: 200, headers: {{'Content-Type': 'application/json'}}}});
  }}
  if (offline) throw new TypeError('Synthetic network cut');
  if (endpoint === '/auth/identify') {{
    return new Response(JSON.stringify({{method: 'password'}}), {{status: 200, headers: {{'Content-Type': 'application/json'}}}});
  }}
  if (endpoint === '/auth/login') {{
    return new Response(JSON.stringify({{expires_at: null}}), {{status: 200, headers: {{'Content-Type': 'application/json'}}}});
  }}
  if (endpoint === '/auth/oidc/departments') {{
    return new Response(JSON.stringify({{departments: [{{id: 'dept-1', name: 'Dept One'}}]}}), {{status: 200, headers: {{'Content-Type': 'application/json'}}}});
  }}
  if (endpoint === '/auth/oidc/department') {{
    return new Response(JSON.stringify({{expires_at: null, display_name: 'Staff (test)', return_to: '/#home'}}), {{status: 200, headers: {{'Content-Type': 'application/json'}}}});
  }}
  throw new Error('Unexpected fetch: ' + path + ' ' + (options.method || 'GET'));
}};
"""
        + wrong_origin_js
        + "\n"
        + choose_dept_js
        + "\n"
        + show_login_js
        + r"""
// 1. Fresh sign-in: type account name, cut network, press Continue.
await showLogin();
const form = root.querySelector('form');
const user = form.querySelector('input[autocomplete="username"]');
const pw = form.querySelector('#current-password');
const submit = form.querySelector('button[type=submit]');
const errBox = form.querySelector('#login-error');

user.value = 'coordinator';
offline = true;
await form.dispatch('submit');
const afterOfflineContinue = {
  error: errBox.textContent,
  username: user.value,
  usernameReadOnly: user.readOnly,
  submitText: submit.textContent,
  submitDisabled: submit.disabled,
  submitBusy: submit.getAttribute('aria-busy'),
  pwHidden: pw.parentNode.hidden,
  focusedIsUser: document.activeElement === user,
};

// Restore network and retry Continue -> advances to password step cleanly.
offline = false;
await form.dispatch('submit');
const afterRetryContinue = {
  error: errBox.textContent,
  username: user.value,
  pwHidden: pw.parentNode.hidden,
  submitText: submit.textContent,
  focusedIsPw: document.activeElement === pw,
};

// 2. Password step: type password, cut network, press Sign in.
pw.value = 'synthetic-pass';
offline = true;
await form.dispatch('submit');
const afterOfflineSignIn = {
  error: errBox.textContent,
  username: user.value,
  password: pw.value,
  pwReadOnly: pw.readOnly,
  pwInvalid: pw.getAttribute('aria-invalid'),
  pwSelectCount: pw.selectCount,
  submitText: submit.textContent,
  submitDisabled: submit.disabled,
  submitBusy: submit.getAttribute('aria-busy'),
  focusedIsSubmit: document.activeElement === submit,
  booted,
};

// Restore network and retry Sign in -> signs in and boots.
offline = false;
await form.dispatch('submit');
const afterRetrySignIn = {booted};

// 3. Remembered account chip: cut network, press Continue -> focuses enabled Continue button.
remembered = {identity: 'id-1', name: 'Coordinator (test)', username: 'coordinator'};
await showLogin();
const chipForm = root.querySelector('form');
const chipUser = chipForm.querySelector('input[autocomplete="username"]');
const chipSubmit = chipForm.querySelector('button[type=submit]');
const chipErr = chipForm.querySelector('#login-error');
offline = true;
await chipForm.dispatch('submit');
const afterChipOffline = {
  error: chipErr.textContent,
  username: chipUser.value,
  submitDisabled: chipSubmit.disabled,
  focusedIsSubmit: document.activeElement === chipSubmit,
};

// 4. Institutional department choice: cut network on Continue -> keeps form and selection for retry.
offline = false;
await chooseDepartment('cont-1', '/auth/start');
const deptForm = root.querySelector('form');
const deptSelect = deptForm.querySelector('select');
const deptSubmit = deptForm.querySelector('button[type=submit]');
const deptErr = root.querySelector('#login-error');
deptSelect.value = 'dept-1';
offline = true;
await deptForm.dispatch('submit');
const afterDeptOffline = {
  error: deptErr.textContent,
  formStillPresent: root.querySelector('form') === deptForm,
  selectedDept: deptSelect.value,
  submitDisabled: deptSubmit.disabled,
  focusedIsSubmit: document.activeElement === deptSubmit,
};
offline = false;
await deptForm.dispatch('submit');
const afterDeptRetry = {booted};

console.log(JSON.stringify({
  afterOfflineContinue,
  afterRetryContinue,
  afterOfflineSignIn,
  afterRetrySignIn,
  afterChipOffline,
  afterDeptOffline,
  afterDeptRetry,
}));
process.exit(0);
"""
    )

    got = _run_node(script)
    assert got['afterOfflineContinue'] == {
        'error': EXPECTED_SIGNIN_MESSAGE,
        'username': 'coordinator',
        'usernameReadOnly': False,
        'submitText': 'Continue',
        'submitDisabled': False,
        'submitBusy': None,
        'pwHidden': True,
        'focusedIsUser': True,
    }
    assert got['afterRetryContinue'] == {
        'error': '',
        'username': 'coordinator',
        'pwHidden': False,
        'submitText': 'Sign in',
        'focusedIsPw': True,
    }
    assert got['afterOfflineSignIn'] == {
        'error': EXPECTED_SIGNIN_MESSAGE,
        'username': 'coordinator',
        'password': 'synthetic-pass',
        'pwReadOnly': False,
        'pwInvalid': None,
        'pwSelectCount': 0,
        'submitText': 'Sign in',
        'submitDisabled': False,
        'submitBusy': None,
        'focusedIsSubmit': True,
        'booted': 0,
    }
    assert got['afterRetrySignIn'] == {'booted': 1}
    assert got['afterChipOffline'] == {
        'error': EXPECTED_SIGNIN_MESSAGE,
        'username': 'coordinator',
        'submitDisabled': False,
        'focusedIsSubmit': True,
    }
    assert got['afterDeptOffline'] == {
        'error': EXPECTED_SIGNIN_MESSAGE,
        'formStillPresent': True,
        'selectedDept': 'dept-1',
        'submitDisabled': False,
        'focusedIsSubmit': True,
    }
    assert got['afterDeptRetry'] == {'booted': 2}
