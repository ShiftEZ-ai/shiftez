"""Invite, password-reset, and change-password set-password flows in Node from the compiled client:
a short password shows one error message in error style, describes the field with that error rather than
the hidden hint, quotes it in the error summary, and recovers cleanly once valid or matching."""
import json
import subprocess

import pytest


SET_PASSWORD_DOM = r"""
class N extends EventTarget {
  constructor(tag = '#text', text = '') {
    super();
    this.tagName = tag.toUpperCase();
    this.nodeType = this.tagName === '#TEXT' ? 3 : 1;
    this.kids = [];
    this.parentElement = null;
    this.attrs = {};
    this.dataset = {};
    this._t = text;
    this._hidden = false;
    this.disabled = false;
    this.readOnly = false;
    this.required = false;
    this._customValidity = '';
    this.style = {setProperty() {}, removeProperty() {}, getPropertyValue() { return ''; }};
    const self = this;
    this.classList = {
      add(...c) { for (const x of c) if (!self._cls().includes(x)) self.attrs.class = [...self._cls(), x].join(' '); },
      remove(...c) { self.attrs.class = self._cls().filter(x => !c.includes(x)).join(' '); },
      contains: c => self._cls().includes(c),
      toggle: (c, on) => ((on ?? !self.classList.contains(c)) ? self.classList.add(c) : self.classList.remove(c)),
    };
  }
  _cls() { return (this.attrs.class || '').split(' ').filter(Boolean); }
  get className() { return this.attrs.class || ''; }
  set className(v) { this.attrs.class = String(v); }
  get id() { return this.attrs.id || ''; }
  set id(v) { this.attrs.id = String(v); }
  get hidden() { return this._hidden; }
  set hidden(v) { this._hidden = Boolean(v); if (this._hidden) this.attrs.hidden = ''; else delete this.attrs.hidden; }
  get type() { return this.attrs.type || (this.tagName === 'INPUT' ? 'text' : ''); }
  set type(v) { this.attrs.type = String(v); }
  get title() { return this.attrs.title || ''; }
  set title(v) { this.attrs.title = String(v); }
  get form() { return this.closest('form'); }
  get offsetParent() { return this.hidden ? null : this.parentElement; }
  setAttribute(k, v) {
    const key = String(k), norm = key.toLowerCase(), val = String(v);
    this.attrs[norm] = val;
    if (norm === 'hidden') this._hidden = true;
    if (norm === 'required') this.required = true;
    if (norm === 'readonly') this.readOnly = true;
    if (norm.startsWith('data-')) {
      const prop = norm.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      this.dataset[prop] = val;
    }
  }
  getAttribute(k) { return this.attrs[String(k).toLowerCase()] ?? null; }
  hasAttribute(k) { return String(k).toLowerCase() in this.attrs; }
  removeAttribute(k) {
    const norm = String(k).toLowerCase();
    delete this.attrs[norm];
    if (norm === 'hidden') this._hidden = false;
    if (norm === 'required') this.required = false;
    if (norm === 'readonly') this.readOnly = false;
    if (norm.startsWith('data-')) {
      const prop = norm.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      delete this.dataset[prop];
    }
  }
  get textContent() { return this.tagName === '#TEXT' ? this._t : this.kids.map(k => k.textContent).join(''); }
  set textContent(v) { this.kids.forEach(k => { k.parentElement = null; }); this.kids = []; if (v !== '') this.append(String(v)); }
  _adopt(n) { if (typeof n === 'string') n = new N('#text', n); n.remove(); n.parentElement = this; return n; }
  append(...ns) { for (const n of ns) this.kids.push(this._adopt(n)); }
  appendChild(n) { this.append(n); return n; }
  prepend(...ns) { this.kids.unshift(...ns.map(n => this._adopt(n))); }
  before(...ns) { const p = this.parentElement; for (const n of ns) { const a = p._adopt(n); p.kids.splice(p.kids.indexOf(this), 0, a); } }
  after(...ns) { const p = this.parentElement; if (!p) return; let prev = this; for (const n of ns) { const a = p._adopt(n); p.kids.splice(p.kids.indexOf(prev) + 1, 0, a); prev = a; } }
  replaceWith(...ns) { this.before(...ns); this.remove(); }
  remove() { const p = this.parentElement; if (p) { p.kids.splice(p.kids.indexOf(this), 1); this.parentElement = null; } }
  replaceChildren(...ns) { this.textContent = ''; this.append(...ns); }
  get children() { return this.kids.filter(k => k.tagName !== '#TEXT'); }
  get childNodes() { return [...this.kids]; }
  get firstChild() { return this.kids[0] || null; }
  get lastElementChild() { return this.children.at(-1) || null; }
  get nextElementSibling() { const p = this.parentElement; if (!p) return null; const cs = p.children; return cs[cs.indexOf(this) + 1] || null; }
  get isConnected() { let n = this; while (n.parentElement) n = n.parentElement; return n === document.body; }
  getRootNode() { let n = this; while (n.parentElement) n = n.parentElement; return n; }
  contains(n) { while (n) { if (n === this) return true; n = n.parentElement; } return false; }
  compareDocumentPosition(other) {
    const order = body.all();
    return order.indexOf(other) < order.indexOf(this) ? 2 : 4;
  }
  closest(s) { let n = this; while (n && !n.matches(s)) n = n.parentElement; return n; }
  matches(s) {
    return s.split(',').some(part => {
      const trimmed = part.trim().replace(/^:scope\s*>\s*/, '');
      const segments = trimmed.split(/\s*>\s*/);
      const last = segments.at(-1).split(/\s+/).at(-1);
      if (/:hover|:modal/.test(last)) return false;
      const tag = (last.match(/^[a-z]+/i) || [])[0];
      const bare = last.replace(/:not\([^)]*\)/g, '');
      const nots = [...last.matchAll(/:not\(([^)]*)\)/g)].map(x => x[1]);
      const ok = (sel, n) =>
        [...sel.matchAll(/\.([\w-]+)/g)].every(x => n.classList.contains(x[1])) &&
        [...sel.matchAll(/#([\w-]+)/g)].every(x => n.id === x[1]) &&
        [...sel.matchAll(/\[([\w-]+)(?:(=|~=)["']?([^"'\]]*)["']?)?\]/g)].every(x => {
          const [, attr, op, val] = x;
          if (!op) return attr === 'hidden' ? n.hidden : n.hasAttribute(attr);
          const got = n.getAttribute(attr);
          if (got === null) return false;
          return op === '~=' ? got.split(/\s+/).includes(val) : got === val;
        });
      return this.tagName !== '#TEXT' && (!tag || this.tagName === tag.toUpperCase()) && ok(bare, this) && !nots.some(x => x && ok(x, this));
    });
  }
  all() { return this.children.flatMap(k => [k, ...k.all()]); }
  querySelectorAll(s) {
    const trimmed = s.trim();
    const pool = trimmed.startsWith(':scope>') || trimmed.startsWith(':scope >') ? this.children : this.all();
    return pool.filter(n => n.matches(trimmed));
  }
  querySelector(s) { return this.querySelectorAll(s)[0] || null; }
  getBoundingClientRect() { return {top: 0, left: 0, height: 40, width: 320}; }
  scrollIntoView() {}
  focus() { document.activeElement = this; }
  blur() {}
  setSelectionRange() {}
  getClientRects() { return []; }
  showModal() { this.open = true; this.attrs.open = ''; }
  close() { this.open = false; delete this.attrs.open; }
  insertBefore(n, ref) { if (!ref) return this.appendChild(n); ref.before(n); return n; }
  setCustomValidity(m) { this._customValidity = String(m || ''); }
  get validity() {
    const v = String(this.value || '');
    const customError = Boolean(this._customValidity);
    const valueMissing = Boolean(this.required && !v);
    const minLen = this.getAttribute('minlength');
    const maxLen = this.getAttribute('maxlength');
    const tooShort = Boolean(minLen !== null && v.length > 0 && v.length < Number(minLen));
    const tooLong = Boolean(maxLen !== null && v.length > Number(maxLen));
    const valid = !(customError || valueMissing || tooShort || tooLong);
    return {customError, valueMissing, tooShort, tooLong, rangeUnderflow: false, rangeOverflow: false, badInput: false, typeMismatch: false, patternMismatch: false, valid};
  }
  get validationMessage() {
    const st = this.validity;
    if (st.customError) return this._customValidity;
    if (st.valueMissing) return 'Please fill out this field.';
    if (st.tooShort) return `Please lengthen this text to ${this.getAttribute('minlength')} characters or more.`;
    if (st.tooLong) return `Please shorten this text to ${this.getAttribute('maxlength')} characters or less.`;
    return '';
  }
  checkValidity() {
    if (this.tagName === 'FORM') {
      let ok = true;
      for (const c of this.querySelectorAll('input,select,textarea')) if (!c.disabled && !c.readOnly && !c.checkValidity()) ok = false;
      return ok;
    }
    if (this.disabled || this.readOnly) return true;
    if (this.validity.valid) return true;
    dispatchWithDom(this, new Event('invalid', {cancelable: true, bubbles: false}));
    return false;
  }
  reportValidity() { return this.checkValidity(); }
  click() {
    dispatchWithDom(this, new Event('click', {bubbles: true, cancelable: true}));
    if (this.tagName === 'BUTTON' && (this.getAttribute('type') || 'submit') === 'submit' && !this.disabled) {
      const f = this.closest('form');
      if (f) {
        if (!f.hasAttribute('novalidate') && !f.reportValidity()) return;
        dispatchWithDom(f, new Event('submit', {bubbles: true, cancelable: true}));
      }
    }
  }
}
N.DOCUMENT_POSITION_PRECEDING = 2;
const VAL = {get() { return this._v ?? this.attrs.value ?? ''; }, set(v) { this._v = String(v); }, configurable: true};
Object.defineProperty(N.prototype, 'value', VAL);

class HTMLInputElement extends N { constructor() { super('input'); } }
class HTMLSelectElement extends N { constructor() { super('select'); } }
class HTMLTextAreaElement extends N { constructor() { super('textarea'); } }
class HTMLFormElement extends N { constructor() { super('form'); } }
class HTMLFieldSetElement extends N { constructor() { super('fieldset'); } }
class HTMLButtonElement extends N { constructor() { super('button'); } }
class HTMLDialogElement extends N { constructor() { super('dialog'); } }
const TAG_CLASS = {
  input: HTMLInputElement, select: HTMLSelectElement, textarea: HTMLTextAreaElement,
  form: HTMLFormElement, fieldset: HTMLFieldSetElement, button: HTMLButtonElement, dialog: HTMLDialogElement,
};

const docCapture = new Map(), docBubble = new Map();
function addDoc(type, fn, opts) {
  const cap = typeof opts === 'boolean' ? opts : Boolean(opts && opts.capture);
  const bag = cap ? docCapture : docBubble;
  if (!bag.has(type)) bag.set(type, []);
  bag.get(type).push(fn);
}
function removeDoc(type, fn, opts) {
  const cap = typeof opts === 'boolean' ? opts : Boolean(opts && opts.capture);
  const bag = cap ? docCapture : docBubble;
  if (bag.has(type)) bag.set(type, bag.get(type).filter(f => f !== fn));
}
function dispatchWithDom(target, ev) {
  Object.defineProperty(ev, 'target', {value: target, configurable: true});
  const chain = [];
  for (let p = target.parentElement; p; p = p.parentElement) chain.push(p);
  const ancestors = chain.reverse();
  for (const fn of [...(docCapture.get(ev.type) || [])]) fn.call(document, ev);
  for (const a of ancestors) if (a._cap?.get(ev.type)) for (const fn of [...a._cap.get(ev.type)]) fn.call(a, ev);
  target.dispatchEvent(ev);
  if (ev.bubbles) {
    for (const a of chain) a.dispatchEvent(ev);
    for (const fn of [...(docBubble.get(ev.type) || [])]) fn.call(document, ev);
  }
  return !ev.defaultPrevented;
}
const origAdd = N.prototype.addEventListener;
N.prototype.addEventListener = function(type, fn, opts) {
  const cap = typeof opts === 'boolean' ? opts : Boolean(opts && opts.capture);
  if (cap) {
    if (!this._cap) this._cap = new Map();
    if (!this._cap.has(type)) this._cap.set(type, []);
    this._cap.get(type).push(fn);
    return;
  }
  return origAdd.call(this, type, fn, opts);
};

globalThis.Node = N;
globalThis.Element = N;
globalThis.HTMLElement = N;
globalThis.HTMLInputElement = HTMLInputElement;
globalThis.HTMLSelectElement = HTMLSelectElement;
globalThis.HTMLTextAreaElement = HTMLTextAreaElement;
globalThis.HTMLFormElement = HTMLFormElement;
globalThis.HTMLFieldSetElement = HTMLFieldSetElement;
globalThis.HTMLButtonElement = HTMLButtonElement;
globalThis.HTMLDialogElement = HTMLDialogElement;
globalThis.CSS = {escape: s => s};
globalThis.location = {hash: '', pathname: '/', search: '', replace(u) { this.replaced = u; }};
globalThis.history = {pushState() {}, replaceState() {}};
globalThis.innerHeight = 900;
globalThis.innerWidth = 1440;
globalThis.MutationObserver = class { observe() {} disconnect() {} };
globalThis.ResizeObserver = class { observe() {} disconnect() {} };
globalThis.requestAnimationFrame = f => setTimeout(f, 0);
globalThis.matchMedia = () => ({matches: false, addEventListener() {}, removeEventListener() {}});
globalThis.getComputedStyle = () => ({getPropertyValue: () => ''});
globalThis.localStorage = {
  _data: new Map(),
  getItem(k) { return this._data.has(k) ? this._data.get(k) : null; },
  setItem(k, v) { this._data.set(k, String(v)); },
  removeItem(k) { this._data.delete(k); },
  clear() { this._data.clear(); },
};
const body = new N('body');
globalThis.document = {
  cookie: 'rota_csrf=fictional',
  title: '',
  body,
  documentElement: Object.assign(new N('html'), {clientWidth: 1440, clientHeight: 900}),
  activeElement: body,
  createElement(t) { const C = TAG_CLASS[t.toLowerCase()]; return C ? new C() : new N(t); },
  createElementNS(_, t) { return new N(t); },
  createTextNode(t) { return new N('#text', String(t)); },
  querySelector: s => body.querySelector(s),
  querySelectorAll: s => body.querySelectorAll(s),
  getElementById: id => body.all().find(n => n.id === id) || null,
  addEventListener: addDoc,
  removeEventListener: removeDoc,
};
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout: (fn, ms) => (ms >= 1000 ? 0 : setTimeout(fn, 0)),
  clearTimeout,
  innerHeight: 900,
  innerWidth: 1440,
  scrollY: 0,
});
globalThis.addEventListener = () => {};
globalThis.removeEventListener = () => {};
const json = b => new Response(JSON.stringify(b), {headers: {'Content-Type': 'application/json'}});
const settle = async () => { for (let i = 0; i < 10; i++) await new Promise(r => setImmediate(r)); };
const typeInto = (input, value) => {
  input.value = value;
  dispatchWithDom(input, new Event('input', {bubbles: true}));
};
const blurFrom = input => {
  dispatchWithDom(input, new Event('focusout', {bubbles: true}));
};
const describedTexts = input => (input.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean).map(id => {
  const n = document.getElementById(id);
  return n ? {id, cls: n.className, hidden: n.hidden, text: n.textContent} : {id, missing: true};
});
const visibleMessages = wrap => wrap.querySelectorAll('small').filter(s => !s.hidden).map(s => ({id: s.id, cls: s.className, text: s.textContent}));
"""


def _run_node(client_modules, script_body):
    script = (
        SET_PASSWORD_DOM
        + script_body
        .replace('ACCOUNTS_URL', json.dumps((client_modules / 'accounts.js').as_uri()))
        .replace('DOM_URL', json.dumps((client_modules / 'dom.js').as_uri()))
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.parametrize('purpose', ['invite', 'reset'])
def test_set_password_short_password_shows_single_error_aria_and_recovers(client_modules, purpose):
    got = _run_node(client_modules, f"""
const posts = [];
globalThis.fetch = async (path, opts) => {{
  if (opts?.method === 'POST') {{
    posts.push({{path: String(path), body: JSON.parse(opts.body)}});
    return json({{sign_in: '/'}});
  }}
  return json({{
    purpose: {json.dumps(purpose)},
    display_name: 'Fictional Staff Member',
    username: 'staff.member.example',
    expires_at: '2026-12-20T12:00:00Z',
  }});
}};
const {{accountLinkPage}} = await import(ACCOUNTS_URL);
const root = document.createElement('div');
document.body.append(root);
await accountLinkPage(root, 'synthetic-token');
await settle();

const form = root.querySelector('form');
const inputs = form.querySelectorAll('input').filter(i => i.type === 'password');
const first = inputs[0], second = inputs[1];
const firstWrap = first.closest('.field'), secondWrap = second.closest('.field');
const summaryBox = form.querySelector('#login-error');
const submit = form.querySelector('button[type=submit]');

const snapshot = () => ({{
  firstInvalid: first.getAttribute('aria-invalid'),
  firstDescribed: describedTexts(first),
  firstVisible: visibleMessages(firstWrap),
  firstErrorCount: firstWrap.querySelectorAll('.field-error').length,
  secondInvalid: second.getAttribute('aria-invalid'),
  secondVisible: visibleMessages(secondWrap),
  summary: summaryBox.textContent,
}});

// 1. Initial state: standing hint shown, aria-describedby points to hint, no error.
const initial = snapshot();

// 2. Short password (< 12 chars): typing, leaving field, and submitting all keep one error in error style.
typeInto(first, 'short');
const afterShortInput = snapshot();
blurFrom(first);
const afterShortBlur = snapshot();
submit.click();
await settle();
const afterShortSubmit = snapshot();

// 3. Matching short confirmation still reports New password's short error in the summary.
typeInto(second, 'short');
submit.click();
await settle();
const afterBothShortSubmit = snapshot();

// 4. Disallowed password (>= 12 chars equal to username) uses the same single error slot.
typeInto(first, 'staff.member.example');
const afterUsernameInput = snapshot();

// 5. Valid password (>= 12 chars): error clears cleanly and standing strength hint returns.
typeInto(first, 'correct horse battery staple');
const afterValidFirst = snapshot();

// 6. Confirm-password mismatch on blur/submit, then recovery when New password or Repeat matches.
typeInto(second, 'different long passphrase');
blurFrom(second);
const afterMismatchBlur = snapshot();
submit.click();
await settle();
const afterMismatchSubmit = snapshot();

// Updating first to match second clears second's mismatch error immediately.
typeInto(first, 'different long passphrase');
const afterFirstMatchesSecond = snapshot();

// Clearing first back to empty returns cleanly to the initial standing hint.
typeInto(first, '');
const afterClearFirst = snapshot();

// 7. Empty submit shows the single field-error and hides the hint; typing into Repeat keeps New password's error.
submit.click();
await settle();
const afterEmptySubmit = snapshot();
typeInto(second, 'typed while first empty');
const afterSecondWhileFirstEmpty = snapshot();

// 8. Final valid submission succeeds once both fields match and are >= 12 chars.
typeInto(first, 'correct horse battery staple');
typeInto(second, 'correct horse battery staple');
const beforeSuccessSubmit = snapshot();
submit.click();
await settle();

console.log(JSON.stringify({{
  initial,
  afterShortInput,
  afterShortBlur,
  afterShortSubmit,
  afterBothShortSubmit,
  afterUsernameInput,
  afterValidFirst,
  afterMismatchBlur,
  afterMismatchSubmit,
  afterFirstMatchesSecond,
  afterClearFirst,
  afterEmptySubmit,
  afterSecondWhileFirstEmpty,
  beforeSuccessSubmit,
  postCount: posts.length,
  postedPath: posts[0]?.path || '',
  successShown: root.textContent.includes('Taking you to sign-in'),
}}));
process.exit(0);
""")

    # 1. Initial state
    assert got['initial']['firstInvalid'] is None
    assert len(got['initial']['firstVisible']) == 1
    assert got['initial']['firstVisible'][0]['cls'] == 'hint'
    assert 'At least 12 characters' in got['initial']['firstVisible'][0]['text']
    assert len(got['initial']['firstDescribed']) == 1
    assert got['initial']['firstDescribed'][0]['cls'] == 'hint'
    assert got['initial']['summary'] == ''

    # 2. Short password (< 12 chars) across input, blur, and submit
    for state in (got['afterShortInput'], got['afterShortBlur'], got['afterShortSubmit'], got['afterBothShortSubmit']):
        assert state['firstInvalid'] == 'true', state
        assert state['firstErrorCount'] == 1, state
        assert len(state['firstVisible']) == 1, state
        assert state['firstVisible'][0]['cls'] == 'field-error', state
        assert state['firstVisible'][0]['text'] == 'Too short: use at least 12 characters', state
        assert len(state['firstDescribed']) == 1, state
        assert state['firstDescribed'][0]['cls'] == 'field-error', state
        assert state['firstDescribed'][0]['text'] == 'Too short: use at least 12 characters', state
        assert state['firstDescribed'][0]['hidden'] is False, state

    # Error summary on submit quotes "Too short: use at least 12 characters" and never "New password: At least 12 characters"
    assert 'Too short: use at least 12 characters' in got['afterShortSubmit']['summary']
    assert 'New password: At least 12 characters' not in got['afterShortSubmit']['summary']
    assert got['afterBothShortSubmit']['summary'] == 'New password: Too short: use at least 12 characters.'

    # 4. Username-matching password uses the same single field-error
    assert got['afterUsernameInput']['firstInvalid'] == 'true'
    assert got['afterUsernameInput']['firstErrorCount'] == 1
    assert len(got['afterUsernameInput']['firstVisible']) == 1
    assert got['afterUsernameInput']['firstVisible'][0]['cls'] == 'field-error'
    assert 'sign-in name' in got['afterUsernameInput']['firstVisible'][0]['text']

    # 5. Valid password (>= 12 chars) clears error and returns to hint
    assert got['afterValidFirst']['firstInvalid'] is None
    assert len(got['afterValidFirst']['firstVisible']) == 1
    assert 'hint' in got['afterValidFirst']['firstVisible'][0]['cls'].split()
    assert got['afterValidFirst']['firstVisible'][0]['text'] == 'Strong'
    assert len(got['afterValidFirst']['firstDescribed']) == 1
    assert 'hint' in got['afterValidFirst']['firstDescribed'][0]['cls'].split()
    assert got['afterValidFirst']['summary'] == ''

    # 6. Confirm-password mismatch & recovery
    assert got['afterMismatchBlur']['secondInvalid'] == 'true'
    assert len(got['afterMismatchBlur']['secondVisible']) == 1
    assert got['afterMismatchBlur']['secondVisible'][0]['text'] == 'The two passwords differ.'
    assert 'The two passwords differ' in got['afterMismatchSubmit']['summary']
    assert got['afterFirstMatchesSecond']['secondInvalid'] is None
    assert got['afterFirstMatchesSecond']['secondVisible'] == []

    # Clearing first returns to initial hint
    assert got['afterClearFirst']['firstInvalid'] is None
    assert len(got['afterClearFirst']['firstVisible']) == 1
    assert got['afterClearFirst']['firstVisible'][0]['cls'] == 'hint'
    assert 'At least 12 characters' in got['afterClearFirst']['firstVisible'][0]['text']
    assert got['afterClearFirst']['firstDescribed'][0]['cls'] == 'hint'

    # 7. Empty submit uses the same single error slot and typing in Repeat does not clear New password's error
    assert got['afterEmptySubmit']['firstInvalid'] == 'true'
    assert got['afterEmptySubmit']['firstErrorCount'] == 1
    assert len(got['afterEmptySubmit']['firstVisible']) == 1
    assert got['afterEmptySubmit']['firstVisible'][0]['cls'] == 'field-error'
    assert got['afterEmptySubmit']['firstDescribed'][0]['cls'] == 'field-error'
    assert got['afterSecondWhileFirstEmpty']['firstInvalid'] == 'true'
    assert len(got['afterSecondWhileFirstEmpty']['firstVisible']) == 1

    # 8. Valid submit succeeds once
    assert got['beforeSuccessSubmit']['firstInvalid'] is None
    assert got['beforeSuccessSubmit']['secondInvalid'] is None
    assert got['postCount'] == 1
    assert got['postedPath'] == '/api/account-links/synthetic-token'
    assert got['successShown'] is True


def test_change_password_dialog_shares_single_error_and_summary(client_modules):
    got = _run_node(client_modules, r"""
globalThis.fetch = async () => json({sessions_ended: 0});
const {changePasswordDialog} = await import(ACCOUNTS_URL);
changePasswordDialog('staff.member');
await settle();

const dlg = document.querySelector('dialog');
const form = dlg.querySelector('form');
const inputs = form.querySelectorAll('input').filter(i => i.type === 'password');
const [current, first, second] = inputs;
const firstWrap = first.closest('.field');
const submit = form.querySelector('button[type=submit]');

typeInto(current, 'existing long password');
typeInto(first, 'short');
typeInto(second, 'short');
submit.click();
await settle();

const onShort = {
  invalid: first.getAttribute('aria-invalid'),
  visible: visibleMessages(firstWrap),
  errorCount: firstWrap.querySelectorAll('.field-error').length,
  described: describedTexts(first),
  summary: form.querySelector('.notice.error')?.textContent || '',
};

typeInto(first, 'correct horse battery staple');
const afterRecover = {
  invalid: first.getAttribute('aria-invalid'),
  visible: visibleMessages(firstWrap),
  described: describedTexts(first),
};

console.log(JSON.stringify({onShort, afterRecover}));
process.exit(0);
""")
    assert got['onShort']['invalid'] == 'true'
    assert got['onShort']['errorCount'] == 1
    assert len(got['onShort']['visible']) == 1
    assert got['onShort']['visible'][0]['cls'] == 'field-error'
    assert got['onShort']['visible'][0]['text'] == 'Too short: use at least 12 characters'
    assert len(got['onShort']['described']) == 1
    assert got['onShort']['described'][0]['cls'] == 'field-error'
    assert got['onShort']['summary'] == 'New password: Too short: use at least 12 characters.'

    assert got['afterRecover']['invalid'] is None
    assert len(got['afterRecover']['visible']) == 1
    assert 'hint' in got['afterRecover']['visible'][0]['cls'].split()
    assert got['afterRecover']['visible'][0]['text'] == 'Strong'
    assert len(got['afterRecover']['described']) == 1
    assert 'hint' in got['afterRecover']['described'][0]['cls'].split()
