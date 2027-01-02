"""Compiled-client regression tests for unified Withdraw confirmation, reason, and Undo contract (issue 491)."""
from pathlib import Path

from tests.test_client_bulk_permissions import _run_node

ROOT = Path(__file__).resolve().parents[1]
APP_TS = (ROOT / 'apps/web/src/app.ts').read_text(encoding='utf-8')
PEOPLE_PAGE_TS = (ROOT / 'apps/web/src/people_page.ts').read_text(encoding='utf-8')
BULK_CHANGE_TS = (ROOT / 'apps/web/src/bulk_change.ts').read_text(encoding='utf-8')

DOM_EXTRAS = r"""
const {createHash: _createHash} = await import('node:crypto');
// Compute SHA-256 synchronously inside Promise.resolve so api.ts bodyId() never waits on
// Node's libuv threadpool (which can outlast setImmediate settle() loops on busy CI runners).
const _syncSubtle = {
  digest: (_alg, data) => {
    const view = ArrayBuffer.isView(data)
      ? new Uint8Array(data.buffer, data.byteOffset, data.byteLength)
      : new Uint8Array(data);
    const out = _createHash('sha256').update(view).digest();
    return Promise.resolve(out.buffer.slice(out.byteOffset, out.byteOffset + out.byteLength));
  },
};
Object.defineProperty(globalThis.crypto, 'subtle', {value: _syncSubtle, configurable: true});
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(r => setImmediate(r)); };
// Deterministic timers: zero-delay callbacks run via setImmediate, while positive-delay UI timers
// (loading.ts 300/400 ms busy hold, 500 ms preview debounce, toast auto-dismiss, armed disarm) stay parked
// so slow CI runners never race with real wall-clock timeouts.
let _nextTimerId = 1;
const _zeroTimers = new Map();
const _detSetTimeout = (cb, ms = 0, ...args) => {
  const id = _nextTimerId++;
  if (Number(ms) <= 0) {
    const h = setImmediate(() => { _zeroTimers.delete(id); cb(...args); });
    _zeroTimers.set(id, h);
  }
  return id;
};
const _detClearTimeout = id => {
  const h = _zeroTimers.get(id);
  if (h) { clearImmediate(h); _zeroTimers.delete(id); }
};
globalThis.setTimeout = _detSetTimeout;
globalThis.clearTimeout = _detClearTimeout;
if (typeof window !== 'undefined') { window.setTimeout = _detSetTimeout; window.clearTimeout = _detClearTimeout; }
document.getElementById = id => document.querySelector('#' + id);
ResizeObserver.prototype.unobserve = () => {};
globalThis.Element = N;
Object.defineProperty(N.prototype, 'options', {
  get() { return this.querySelectorAll('option'); },
  configurable: true,
});
N.prototype.showModal = function () { this.open = true; this.attrs.open = ''; };
N.prototype.close = function () { this.open = false; delete this.attrs.open; };
N.prototype.scrollIntoView = function () {};
N.prototype.setCustomValidity = function () {};
// Match browser DOM capture-before-bubble ordering on EventTarget so armed({capture:true}) intercepts click before button().
const _baseAdd = N.prototype.addEventListener, _baseDispatch = N.prototype.dispatchEvent;
N.prototype.addEventListener = function (type, fn, opts) {
  const cap = typeof opts === 'boolean' ? opts : !!opts?.capture;
  if (cap) { (this._cap = this._cap || new Map()).set(type, [...(this._cap.get(type) || []), fn]); return; }
  return _baseAdd.call(this, type, fn, opts);
};
N.prototype.dispatchEvent = function (ev) {
  let stopped = false;
  const _origStop = ev.stopImmediatePropagation?.bind(ev);
  ev.stopImmediatePropagation = () => { stopped = true; _origStop?.(); };
  for (const fn of [...(this._cap?.get(ev.type) || [])]) { if (stopped) break; fn.call(this, ev); }
  return stopped ? !ev.defaultPrevented : _baseDispatch.call(this, ev);
};
globalThis.requestAnimationFrame = cb => setTimeout(() => cb(0), 0);
globalThis.cancelAnimationFrame = id => clearTimeout(id);
const matchSingle = (node, seg) => {
  if (!seg || node.tagName === '#TEXT' || /:hover|:modal/.test(seg)) return false;
  const tag = (seg.match(/^[a-z][a-z0-9]*/i) || [])[0];
  if (tag && node.tagName !== tag.toUpperCase()) return false;
  const bare = seg.replace(/:not\([^)]*\)/g, '').replace(/\[[^\]]*\]/g, '');
  if (![...bare.matchAll(/\.([\w-]+)/g)].every(x => node.classList.contains(x[1]))) return false;
  if (![...bare.matchAll(/#([\w-]+)/g)].every(x => node.id === x[1])) return false;
  if (/:disabled\b/.test(bare) && !node.disabled) return false;
  for (const [, attr, prefix, val] of seg.replace(/:not\([^)]*\)/g, '').matchAll(/\[([\w-]+)(?:(\^)?=["']?([^\]"']*)["']?)?\]/g)) {
    if (val === undefined) {
      if (!(attr === 'hidden' ? node.hidden : node.hasAttribute(attr))) return false;
    } else {
      const got = node.getAttribute(attr);
      if (got === null) return false;
      if (prefix === '^' ? !got.startsWith(val) : got !== val) return false;
    }
  }
  for (const [, inner] of seg.matchAll(/:not\(([^)]*)\)/g)) {
    if (inner.split(',').some(p => matchSingle(node, p.trim()))) return false;
  }
  return true;
};
N.prototype.matches = function (selector) {
  return selector.split(',').some(raw => {
    const tokens = raw.trim().replace(/^:scope>\s*/, '').split(/\s+/).filter(t => t && t !== '>');
    if (!tokens.length || !matchSingle(this, tokens.at(-1))) return false;
    let cur = this.parentElement;
    for (let i = tokens.length - 2; i >= 0; i--) {
      while (cur && !matchSingle(cur, tokens[i])) cur = cur.parentElement;
      if (!cur) return false;
      cur = cur.parentElement;
    }
    return true;
  });
};
N.prototype.reportValidity = function () {
  for (const field of this.querySelectorAll('textarea, input, select')) {
    const v = String(field.value || '');
    if (field.required && !v) return false;
    const min = Number(field.minLength || field.getAttribute('minlength') || 0);
    if (min > 0 && v.length < min) return false;
  }
  return true;
};
"""


def test_card_and_bulk_withdraw_share_command_confirmation_source():
    assert "collectionAction(kind,'withdraw')" in PEOPLE_PAGE_TS
    assert 'commandConfirmation(action)' in PEOPLE_PAGE_TS
    assert "const withdrawn:Record<string,string>={" not in APP_TS
    assert "const withdrawn:Record<string,string>={" not in PEOPLE_PAGE_TS
    assert 'commandConfirmation(' in BULK_CHANGE_TS
    assert 'bulkBodyConfirmation(' in BULK_CHANGE_TS
    assert "a.kind.endsWith('.withdraw')" not in BULK_CHANGE_TS


def test_command_confirmation_facts_from_bulk_collections(client_modules):
    got = _run_node(
        client_modules,
        {'bulkMod': 'bulk.js'},
        r"""
const withdrawCols = ['memberships', 'eligibilities', 'programme_memberships', 'wishes'];
const withdrawals = Object.fromEntries(withdrawCols.map(c => {
  const action = bulkMod.collectionAction(c, 'withdraw');
  return [c, {kind: action?.kind, confirm: bulkMod.commandConfirmation(action)}];
}));
const armedActions = {
  membershipEnd: bulkMod.commandConfirmation(bulkMod.collectionAction('memberships', 'end')),
  eligibilityEnd: bulkMod.commandConfirmation(bulkMod.collectionAction('eligibilities', 'end')),
  grantRevoke: bulkMod.commandConfirmation(bulkMod.collectionAction('grants', 'revoke')),
  availabilityRetract: bulkMod.commandConfirmation(bulkMod.collectionAction('availability', 'retract')),
  rotationRemove: bulkMod.commandConfirmation(bulkMod.collectionAction('rotations', 'remove')),
  personAnonymise: bulkMod.commandConfirmation(bulkMod.collectionAction('people', 'anonymise')),
  policyDecline: bulkMod.commandConfirmation(bulkMod.collectionAction('policies', 'decline')),
  policyRetire: bulkMod.commandConfirmation(bulkMod.collectionAction('policies', 'retire')),
};
const mixedWithdrawAndEnd = bulkMod.bulkChangeConfirmation('memberships', [
  {item_kind: 'membership.withdraw'},
  {item_kind: 'membership.end'},
]);
const withdrawBody = bulkMod.bulkBodyConfirmation('eligibilities', {
  item_kind: 'eligibility.withdraw',
  items: [{target_id: 'e-1', expected_revision: 1}],
});
const switchOffChange = bulkMod.bulkChangeConfirmation('services', [{field: 'active', how: 'set', value: false}]);
const routineChange = bulkMod.bulkChangeConfirmation('memberships', [{field: 'starts_on', how: 'set', value: '2028-07-01'}], 'membership.update_dates');
const grantWithdraw = bulkMod.collectionAction('grants', 'withdraw') ?? null;
Object.assign(out, {withdrawals, armedActions, mixedWithdrawAndEnd, withdrawBody, switchOffChange, routineChange, grantWithdraw});
""",
    )
    for col, entry in got['withdrawals'].items():
        c = entry['confirm']
        assert c['preview'] is True, (col, c)
        assert c['requireReason'] is True, (col, c)
        assert c['armed'] is False, (col, c)
        assert c['undoable'] is True, (col, c)
        assert c['withdrawal'] is True, (col, c)
    for name, c in got['armedActions'].items():
        assert c['preview'] is True, (name, c)
        assert c['requireReason'] is True, (name, c)
        assert c['armed'] is True, (name, c)
        assert c['withdrawal'] is False, (name, c)
    assert got['armedActions']['personAnonymise']['undoable'] is False
    assert got['mixedWithdrawAndEnd']['armed'] is True and got['mixedWithdrawAndEnd']['requireReason'] is True
    assert got['withdrawBody']['preview'] is True and got['withdrawBody']['armed'] is False and got['withdrawBody']['withdrawal'] is True
    assert got['switchOffChange']['armed'] is True and got['switchOffChange']['verb'] == 'Switch off'
    assert got['routineChange']['preview'] is False and got['routineChange']['requireReason'] is False and got['routineChange']['armed'] is False
    assert got['grantWithdraw'] is None


def test_bulk_withdraw_is_reasoned_previewed_one_press_undoable_and_notifies_before_refresh(client_modules):
    got = _run_node(
        client_modules,
        {'bulkMod': 'bulk.js', 'changeMod': 'bulk_change.js', 'tableMod': 'table_view.js'},
        DOM_EXTRAS
        + r"""
tableMod.setTableAccount('acct-1', 'dept-1');
bulkMod.setBulkContext({
  conditionFields: () => [],
  choices: () => undefined,
  permits: () => true,
  labelOf: (_, id) => id,
});

const requests = [];
const undoPayload = {
  item_kind: 'membership.restore',
  items: [{target_id: 'm-1', expected_revision: 2}],
  reason: 'Undo: Added to wrong person',
};
globalThis.fetch = async (path, init) => {
  const url = String(path);
  const body = init?.body ? JSON.parse(String(init.body)) : null;
  requests.push({url, body});
  const reply = data => new Response(JSON.stringify(data), {headers: {'Content-Type': 'application/json'}});
  if (url.startsWith('/api/bulk/settings')) return reply({settings: {bulk_direct_max: 20}});
  if (url.startsWith('/api/table-views')) return reply({views: [], defaults: {}});
  if (url.startsWith('/api/conditions/catalogue')) return reply({tokens: []});
  if (url.startsWith('/api/commands/preview')) {
    return reply({
      source_fingerprint: 'fp-withdraw-1',
      undoable: true,
      counts: {ready: 1, unchanged: 0, problem: 0, waiting: 0, fixed: 0, skipped: 0},
      published_impact: {count: 0, sessions: []},
      draft_impact: {count: 0, sessions: []},
      items: [{index: 0, target_id: 'm-1', result: 'ready', before: {withdrawn: false}, after: {withdrawn: true}, record: {id: 'm-1', name: 'Trainee'}}],
    });
  }
  if (url.startsWith('/api/commands')) {
    return reply({
      batch_id: 'b-1',
      count: 1,
      counts: {changed: 1, skipped: 0, refused: 0, waiting: 0, unchanged: 0},
      items: [{index: 0, target_id: 'm-1', result: 'changed', before: {withdrawn: false}, after: {withdrawn: true}, record: {id: 'm-1', name: 'Trainee'}}],
      undo: {kind: 'bulk.apply', payload: undoPayload},
      staged: null,
      staged_count: 0,
    });
  }
  return reply({});
};

const timeline = [];
let releaseRefresh;
const refreshPromise = new Promise(resolve => { releaseRefresh = resolve; });

changeMod.openChange({
  collection: 'memberships',
  noun: ['rank membership', 'rank memberships'],
  ids: ['m-1'],
  revision: () => 1,
  table: 'related-memberships',
  onDone: async () => {
    const toastBefore = document.querySelector('#toast-tray .toast')?.textContent || '';
    const hasUndoBefore = !!document.querySelector('#toast-tray .toast-action');
    timeline.push({event: 'onDone-start', toastBefore, hasUndoBefore});
    await refreshPromise;
    timeline.push({event: 'onDone-end'});
  },
});
await settle();

const panel = document.querySelector('.dock-panel');
const form = panel.querySelector('form.bulk-form');
const reason = form.querySelector('textarea');
const what = form.querySelector('.bulk-changes select');
const nextBtn = form.querySelector('.bulk-foot button.primary');

const initial = {
  required: !!reason.required,
  placeholder: reason.placeholder || '',
  nextText: nextBtn.textContent.trim(),
};

// Choose Withdraw action in Change form.
what.value = 'a:withdraw';
what.dispatchEvent(new Event('change', {bubbles: true}));
await settle();

const afterPickWithdraw = {
  required: !!reason.required,
  minLength: Number(reason.minLength || 0),
  maxLength: Number(reason.maxLength || 0),
  placeholder: reason.placeholder || '',
  nextText: nextBtn.textContent.trim(),
  hint: form.querySelector('.bulk-value')?.textContent?.trim() || '',
};

// Empty or short reason blocks Preview before any network call.
const previewBeforeInvalid = requests.filter(r => r.url.includes('/api/commands/preview')).length;
reason.value = 'No';
nextBtn.click();
await settle();
const previewAfterShort = requests.filter(r => r.url.includes('/api/commands/preview')).length;

// Whitespace-only reason is also rejected.
reason.value = '   ';
nextBtn.click();
await settle();
const previewAfterBlank = requests.filter(r => r.url.includes('/api/commands/preview')).length;

// Valid reason opens Preview (never light path even with bulk_direct_max: 20).
reason.value = 'Added to wrong person';
nextBtn.click();
await settle();

const applyBtn = panel.querySelector('.bulk-foot button.primary');
const previewState = {
  heading: panel.querySelector('h3')?.textContent?.trim() || '',
  applyText: applyBtn?.textContent?.trim() || '',
  commandsSentSoFar: requests.filter(r => r.url.endsWith('/api/commands')).length,
};

// Switch Back → End: Apply MUST be armed ("Confirm end 1?").
panel.querySelector('.bulk-foot button.secondary').click();
await settle();
what.value = 'a:end';
what.dispatchEvent(new Event('change', {bubbles: true}));
await settle();
const endDate = form.querySelector('.bulk-value input.date-text');
if (endDate) {
  endDate.value = '2028-07-02';
  endDate.dispatchEvent(new Event('change', {bubbles: true}));
}
nextBtn.click();
await settle();
const endApplyBtn = panel.querySelector('.bulk-foot button.primary');
endApplyBtn.click();
await settle();
const endArmedState = {
  armedText: endApplyBtn.textContent.trim(),
  armedClass: endApplyBtn.classList.contains('armed'),
  commandsSentAfterFirstClick: requests.filter(r => r.url.endsWith('/api/commands')).length,
};

// Switch Back → Withdraw again: Apply MUST be one-press (NOT armed) and notify BEFORE refresh finishes!
panel.querySelector('.bulk-foot button.secondary').click();
await settle();
what.value = 'a:withdraw';
what.dispatchEvent(new Event('change', {bubbles: true}));
await settle();
nextBtn.click();
await settle();
const withdrawApplyBtn = panel.querySelector('.bulk-foot button.primary');
withdrawApplyBtn.click();
await settle();

const afterOnePressWhileRefreshing = {
  commandsSent: requests.filter(r => r.url.endsWith('/api/commands')).length,
  sentKind: requests.find(r => r.url.endsWith('/api/commands'))?.body?.kind,
  sentChanges: requests.find(r => r.url.endsWith('/api/commands'))?.body?.payload?.changes,
  sentReason: requests.find(r => r.url.endsWith('/api/commands'))?.body?.payload?.reason,
  armedClass: withdrawApplyBtn.classList.contains('armed'),
  timeline: [...timeline],
};

releaseRefresh();
await settle();

const afterRefresh = {
  heading: panel.querySelector('h3')?.textContent?.trim() || '',
  hasResultsUndo: [...panel.querySelectorAll('.bulk-foot button')].some(b => b.textContent.trim() === 'Undo the whole change'),
  timeline: [...timeline],
};

Object.assign(out, {
  initial,
  afterPickWithdraw,
  previewBeforeInvalid,
  previewAfterShort,
  previewAfterBlank,
  previewState,
  endArmedState,
  afterOnePressWhileRefreshing,
  afterRefresh,
});
""",
    )
    assert got['initial']['required'] is False
    assert got['initial']['placeholder'] == 'Optional note'
    assert got['afterPickWithdraw']['required'] is True
    assert got['afterPickWithdraw']['minLength'] == 3
    assert got['afterPickWithdraw']['maxLength'] == 500
    assert got['afterPickWithdraw']['placeholder'] == 'Required — why this change is made'
    assert got['afterPickWithdraw']['nextText'] == 'Preview →'
    assert "Each record is withdrawn: it won't apply. Published rotas keep it." in got['afterPickWithdraw']['hint']
    assert got['previewBeforeInvalid'] == got['previewAfterShort'] == got['previewAfterBlank'] == 0
    assert got['previewState'] == {
        'heading': 'Preview — nothing saved yet',
        'applyText': 'Apply ready rows (1) → Results',
        'commandsSentSoFar': 0,
    }
    assert got['endArmedState']['armedClass'] is True
    assert got['endArmedState']['armedText'] == 'Confirm end 1?'
    assert got['endArmedState']['commandsSentAfterFirstClick'] == 0
    assert got['afterOnePressWhileRefreshing']['commandsSent'] == 1
    assert got['afterOnePressWhileRefreshing']['armedClass'] is False
    assert got['afterOnePressWhileRefreshing']['sentKind'] == 'bulk.apply'
    assert got['afterOnePressWhileRefreshing']['sentReason'] == 'Added to wrong person'
    assert got['afterOnePressWhileRefreshing']['sentChanges'] == [{'item_kind': 'membership.withdraw', 'payload': {}}]
    assert got['afterOnePressWhileRefreshing']['timeline'] == [{
        'event': 'onDone-start',
        'toastBefore': '1 rank membership changedUndo',
        'hasUndoBefore': True,
    }]
    assert got['afterRefresh']['heading'] == 'Results'
    assert got['afterRefresh']['hasResultsUndo'] is True
    assert [t['event'] for t in got['afterRefresh']['timeline']] == ['onDone-start', 'onDone-end']


def test_bulk_run_shortcut_for_withdraw_previews_and_applies_on_one_press(client_modules):
    got = _run_node(
        client_modules,
        {'bulkMod': 'bulk.js', 'changeMod': 'bulk_change.js', 'tableMod': 'table_view.js'},
        DOM_EXTRAS
        + r"""
tableMod.setTableAccount('acct-1', 'dept-1');
bulkMod.setBulkContext({
  conditionFields: () => [],
  choices: () => undefined,
  permits: () => true,
  labelOf: (_, id) => id,
});

const sends = [];
globalThis.fetch = async (path, init) => {
  const url = String(path);
  const body = init?.body ? JSON.parse(String(init.body)) : null;
  const reply = data => new Response(JSON.stringify(data), {headers: {'Content-Type': 'application/json'}});
  if (url.startsWith('/api/bulk/settings')) return reply({settings: {bulk_direct_max: 20}});
  if (url.startsWith('/api/table-views')) return reply({views: [], defaults: {}});
  if (url.startsWith('/api/conditions/catalogue')) return reply({tokens: []});
  if (url.startsWith('/api/commands/preview')) {
    return reply({
      source_fingerprint: 'fp-elig-1',
      undoable: true,
      counts: {ready: 1, unchanged: 0, problem: 0, waiting: 0, fixed: 0, skipped: 0},
      published_impact: {count: 0, sessions: []},
      draft_impact: {count: 0, sessions: []},
      items: [{index: 0, target_id: 'e-1', result: 'ready', before: {withdrawn: false}, after: {withdrawn: true}, record: {id: 'e-1', name: 'Clinic A'}}],
    });
  }
  if (url.startsWith('/api/commands')) {
    sends.push(body);
    return reply({
      batch_id: 'b-2',
      count: 1,
      counts: {changed: 1, skipped: 0, refused: 0, waiting: 0, unchanged: 0},
      items: [{index: 0, target_id: 'e-1', result: 'changed', before: {withdrawn: false}, after: {withdrawn: true}, record: {id: 'e-1', name: 'Clinic A'}}],
      undo: {kind: 'bulk.apply', payload: {item_kind: 'eligibility.restore', items: [{target_id: 'e-1', expected_revision: 2}], reason: 'Undo'}},
      staged: null,
      staged_count: 0,
    });
  }
  return reply({});
};

await changeMod.runBulk({
  collection: 'eligibilities',
  noun: ['clinic permission', 'clinic permissions'],
  ids: ['e-1'],
  body: {
    item_kind: 'eligibility.withdraw',
    items: [{target_id: 'e-1', expected_revision: 1}],
    reason: 'Added before onboarding',
  },
});
await settle();

const panel = document.querySelector('.dock-panel');
const openedPreview = panel?.querySelector('h3')?.textContent?.trim() || '';
const sendsBeforeClick = sends.length;
const applyBtn = panel?.querySelector('.bulk-foot button.primary');
applyBtn?.click();
await settle();

Object.assign(out, {
  openedPreview,
  sendsBeforeClick,
  sendsAfterOneClick: sends.length,
  armed: applyBtn?.classList.contains('armed') || false,
});
""",
    )
    assert got == {
        'openedPreview': 'Preview — nothing saved yet',
        'sendsBeforeClick': 0,
        'sendsAfterOneClick': 1,
        'armed': False,
    }


def test_single_card_cover_confirmation_honours_shared_withdraw_facts_and_notifies_before_refresh(client_modules):
    got = _run_node(
        client_modules,
        {'bulkMod': 'bulk.js', 'impactMod': 'configuration_impact.js'},
        DOM_EXTRAS
        + r"""
const sends = [];
globalThis.fetch = async (path, init) => {
  const url = String(path);
  const body = init?.body ? JSON.parse(String(init.body)) : null;
  const reply = data => new Response(JSON.stringify(data), {headers: {'Content-Type': 'application/json'}});
  if (url.startsWith('/api/catalogue/preview')) {
    return reply({
      cover_preview: true,
      partial: false,
      cover_limited: false,
      source_fingerprint: 'fp-card-1',
      published_impact: {count: 1, sessions: [{person: 'Dr. Elena Parker', type: 'Day', start: '2028-07-02T08:00:00Z'}]},
      draft_impact: {count: 0, sessions: []},
    });
  }
  if (url.startsWith('/api/commands')) {
    sends.push(body);
    return reply({
      removed_id: 'e-1',
      record: {id: 'e-1', revision: 2},
      published_impact: {count: 1, sessions: [{person: 'Dr. Elena Parker', type: 'Day', start: '2028-07-02T08:00:00Z'}]},
      undo: {kind: 'eligibility.restore', target_id: 'e-1', expected_revision: 2, payload: {reason: body.payload.reason}},
    });
  }
  return reply({});
};

const action = bulkMod.collectionAction('eligibilities', 'withdraw');
const confirm = bulkMod.commandConfirmation(action);
const events = [];
let releaseRefresh;
const refreshHold = new Promise(resolve => { releaseRefresh = resolve; });

const {dialog} = impactMod.coverConfirmation(
  'Withdraw Clinic A?',
  "It won't apply. Published rotas keep it.",
  action.label || 'Withdraw',
  reason => ({kind: action.kind, payload: {reason}, target_id: 'e-1', expected_revision: 1}),
  async result => {
    impactMod.notifyPublishedImpact('Clinic A withdrawn.', result, 'eligibility', 'UTC');
    const toast = document.querySelector('#toast-tray .toast');
    events.push({
      step: 'before-refresh',
      toast: toast?.textContent || '',
      hasUndo: [...(toast?.querySelectorAll('.toast-action') || [])].some(b => b.textContent.trim() === 'Undo'),
    });
    await refreshHold;
    events.push({step: 'after-refresh'});
  },
  confirm,
);
await settle();

const reason = dialog.querySelector('textarea');
const submit = [...dialog.querySelectorAll('button')].find(b => b.getAttribute('type') === 'submit');
const form = dialog.querySelector('form');
const fieldAttrs = {
  required: !!reason.required,
  minLength: Number(reason.minLength || 0),
  maxLength: Number(reason.maxLength || 0),
  submitText: submit.textContent.trim(),
  armedBefore: submit.classList.contains('armed'),
};

reason.value = 'Withdrawn before start';
reason.dispatchEvent(new Event('input', {bubbles: true}));
// First submit runs the cover preview and shows the published duty impact before saving.
form.dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}));
await settle();
const afterImpactCheck = {
  sends: sends.length,
  impactShown: dialog.textContent.includes('1 published duty would need cover'),
};

// Second submit after reading the impact saves on one press (no armed confirm step).
form.dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}));
await settle();
const whileRefreshing = {
  sends: sends.length,
  sentKind: sends[0]?.kind,
  armedAfter: submit.classList.contains('armed'),
  events: [...events],
};

releaseRefresh();
await settle();

// Verify coverConfirmation still arms submit when given an armed confirmation contract (e.g. End).
const endConfirm = bulkMod.commandConfirmation(bulkMod.collectionAction('eligibilities', 'end'));
const {dialog: armedDialog} = impactMod.coverConfirmation(
  'End Clinic A?',
  'The earlier record stays in history.',
  'End',
  reason => ({kind: 'eligibility.end', payload: {reason}, target_id: 'e-1', expected_revision: 1}),
  async () => {},
  endConfirm,
);
const armedSubmit = [...armedDialog.querySelectorAll('button')].find(b => b.getAttribute('type') === 'submit');
armedSubmit.click();
await settle();
const armedCheck = {
  armed: armedSubmit.classList.contains('armed'),
  label: armedSubmit.textContent.trim(),
};

Object.assign(out, {fieldAttrs, afterImpactCheck, whileRefreshing, eventsAfter: [...events], armedCheck});
""",
    )
    assert got['fieldAttrs'] == {
        'required': True,
        'minLength': 3,
        'maxLength': 500,
        'submitText': 'Withdraw',
        'armedBefore': False,
    }
    assert got['afterImpactCheck'] == {'sends': 0, 'impactShown': True}
    assert got['whileRefreshing']['sends'] == 1
    assert got['whileRefreshing']['sentKind'] == 'eligibility.withdraw'
    assert got['whileRefreshing']['armedAfter'] is False
    assert len(got['whileRefreshing']['events']) == 1
    assert got['whileRefreshing']['events'][0]['step'] == 'before-refresh'
    assert 'Clinic A withdrawn.' in got['whileRefreshing']['events'][0]['toast']
    assert '1 published duty now needs cover.' in got['whileRefreshing']['events'][0]['toast']
    assert got['whileRefreshing']['events'][0]['hasUndo'] is True
    assert [e['step'] for e in got['eventsAfter']] == ['before-refresh', 'after-refresh']
    assert got['armedCheck'] == {'armed': True, 'label': 'Confirm end?'}


def test_end_and_remove_dialogs_omit_history_copy_while_grant_revoke_keeps_immediate_warning(client_modules):
    rotation_board_ts = (ROOT / 'apps/web/src/rotation_board.ts').read_text(encoding='utf-8')
    assert 'The earlier record stays in the history.' not in APP_TS
    assert 'The earlier record stays in the history.' not in PEOPLE_PAGE_TS
    assert 'The earlier record stays in the history.' not in rotation_board_ts
    assert "formDialog(`${verb} ${named(r[key])}`,kind==='grants'?'The skill is revoked immediately.':''" in PEOPLE_PAGE_TS
    assert "coverConfirmation('Remove rotation','','Remove'," in rotation_board_ts

    got = _run_node(
        client_modules,
        {'dom': 'dom.js', 'impactMod': 'configuration_impact.js'},
        DOM_EXTRAS
        + r"""
globalThis.fetch = async path => {
  const url = String(path);
  const reply = data => new Response(JSON.stringify(data), {headers: {'Content-Type': 'application/json'}});
  if (url.startsWith('/api/catalogue/preview')) {
    return reply({
      cover_preview: true,
      partial: false,
      cover_limited: false,
      source_fingerprint: 'fp-empty-intro',
      published_impact: {count: 1, sessions: [{person: 'Dr. Elena Parker', type: 'Day', start: '2028-07-02T08:00:00Z'}]},
      draft_impact: {count: 0, sessions: []},
    });
  }
  return reply({});
};

const {dialog: removeDialog, close: closeRemove} = impactMod.coverConfirmation(
  'Remove rotation',
  '',
  'Remove',
  reason => ({kind: 'rotation.remove', payload: {items: [{id: 'rot-1', revision: 1}], reason}}),
  async () => {},
);
const removeReason = removeDialog.querySelector('textarea');
removeReason.value = 'Removed from synthetic schedule';
removeReason.dispatchEvent(new Event('input', {bubbles: true}));
removeDialog.querySelector('form').dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}));
await settle();
const removeResult = {
  headParagraphs: removeDialog.querySelectorAll('.dialog-head p').length,
  hasReason: !!removeReason,
  impactShown: removeDialog.textContent.includes('1 published duty would need cover'),
};
closeRemove();

const {dialog: endDialog, close: closeEnd} = dom.formDialog('End Clinic A', '', form => {
  const day = dom.field('Last day', 'date', '2028-07-01', {required: true});
  const reason = dom.area('Reason', '');
  reason.input.required = true;
  form.append(day.wrap, reason.wrap);
  return async () => {};
}, 'End');
const endResult = {
  headParagraphs: endDialog.querySelectorAll('.dialog-head p').length,
  hasLastDay: !!endDialog.querySelector('input[type="date"]'),
  hasReason: !!endDialog.querySelector('textarea'),
};
closeEnd();

const {dialog: revokeDialog, close: closeRevoke} = dom.formDialog(
  'Revoke Supervision',
  'The skill is revoked immediately.',
  form => {
    const day = dom.field('Last day', 'date', '2028-07-01', {required: true});
    const reason = dom.area('Reason', '');
    reason.input.required = true;
    form.append(day.wrap, reason.wrap);
    return async () => {};
  },
  'Revoke',
);
const revokeHead = [...revokeDialog.querySelectorAll('.dialog-head p')].map(p => p.textContent.trim());
const revokeResult = {
  headParagraphs: revokeHead,
  hasLastDay: !!revokeDialog.querySelector('input[type="date"]'),
  hasReason: !!revokeDialog.querySelector('textarea'),
};
closeRevoke();

Object.assign(out, {removeResult, endResult, revokeResult});
""",
    )
    assert got['removeResult'] == {'headParagraphs': 0, 'hasReason': True, 'impactShown': True}
    assert got['endResult'] == {'headParagraphs': 0, 'hasLastDay': True, 'hasReason': True}
    assert got['revokeResult'] == {
        'headParagraphs': ['The skill is revoked immediately.'],
        'hasLastDay': True,
        'hasReason': True,
    }
