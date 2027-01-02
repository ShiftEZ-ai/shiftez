"""Lane I speed & cancellation guards (Refs #1227):
- Slot-based AbortController cancellation in api.ts (latestSignal, abortSlot, leavePage, clearSessionState, awaitJob).
- Immediate POST & job-wait cancellation in candidates.ts (fillOptions + askRegistry).
- Complete option templates in the people picker and Leave allowances, and superseded search abort safety.
- Per-form preview isolation, reconcileStaleDraft retry protection, and duplicate supervisors-ready suppression in draft_impact.ts.
- Lazy buildPrintData and memoized sessionTest facts in app.ts.

All assertions lock in work done (DOM creation counts, evaluation counts, signal aborts) and exact behavioural equality
using deterministic promise-based arrival gates rather than wall-clock or fixed-turn waits."""
import json

from tests.test_client_app_fragments import cut, node
from tests.test_client_autoschedule_live import CLICKS, FAKE_DOM, node as mod_node
from tests.test_client_people_picker import NOTE_DOM, SELECT_DOM
from tests.test_client_read_recovery import run as run_dom


def test_latest_signal_abort_slot_page_leave_session_reset_and_await_job_wakeup(client_modules):
    api_uri = json.dumps((client_modules / 'api.js').as_uri())
    got = node(f"const api = await import({api_uri});" + r"""
globalThis.window = Object.assign(new EventTarget(), {setTimeout, clearTimeout});
const s1 = api.latestSignal('slot-a');
const other = api.latestSignal('slot-b');
const s2 = api.latestSignal('slot-a');
const afterReplace = {s1: s1.aborted, s2: s2.aborted, other: other.aborted};

// abortSlot with a stale expectedSignal must not abort the active replacement.
api.abortSlot('slot-a', s1);
const afterWrongExpected = {s2: s2.aborted};
api.abortSlot('slot-a', s2);
const afterRightExpected = {s2: s2.aborted, other: other.aborted};

// leavePage aborts every active slot signal.
const s3 = api.latestSignal('slot-c');
api.leavePage();
const afterLeave = {other: other.aborted, s3: s3.aborted};

// clearSessionState aborts every active slot signal.
const s4 = api.latestSignal('slot-d');
api.clearSessionState();
const afterReset = {s4: s4.aborted};

// awaitJob wakes immediately on signal abort instead of waiting on a 60s poll timer.
const waitSignal = api.latestSignal('job-slot');
const pending = api.awaitJob({id: 'j1', status: 'running'}, {every: 60_000, signal: waitSignal});
api.abortSlot('job-slot', waitSignal);
const waitResult = await pending;

console.log(JSON.stringify({afterReplace, afterWrongExpected, afterRightExpected, afterLeave, afterReset, waitResult}));
""")
    assert got == {
        'afterReplace': {'s1': True, 's2': False, 'other': False},
        'afterWrongExpected': {'s2': False},
        'afterRightExpected': {'s2': True, 'other': False},
        'afterLeave': {'other': True, 's3': True},
        'afterReset': {'s4': True},
        'waitResult': None,
    }


def test_candidates_registry_aborts_superseded_and_stopped_fill_options_posts(client_modules):
    api_uri = json.dumps((client_modules / 'api.js').as_uri())
    cand_uri = json.dumps((client_modules / 'candidates.js').as_uri())
    got = node(f"const api = await import({api_uri}); const cand = await import({cand_uri});" + r"""
globalThis.window = Object.assign(new EventTarget(), {setTimeout, clearTimeout});
globalThis.document = {cookie: ''};
const posts = [], waiters = [];
const notify = () => {
  for (let i = waiters.length - 1; i >= 0; i--) {
    if (posts.length >= waiters[i].n) {
      const w = waiters.splice(i, 1)[0];
      clearTimeout(w.timer);
      w.resolve();
    }
  }
};
const waitForPosts = n => posts.length >= n ? Promise.resolve() : new Promise((resolve, reject) => {
  const timer = setTimeout(() => reject(new Error(`Timed out waiting for ${n} fill-options POSTs (saw ${posts.length})`)), 5000);
  waiters.push({n, resolve, timer});
});
globalThis.fetch = (url, opts = {}) => {
  const s = String(url);
  if (s === '/health/service') return Promise.resolve(new Response('', {status: 200}));
  if (s.startsWith('/api/planner/fill-options')) {
    const entry = {body: JSON.parse(opts.body), signal: opts.signal, aborted: false};
    opts.signal?.addEventListener('abort', () => { entry.aborted = true; });
    posts.push(entry);
    notify();
    return new Promise((resolve, reject) => {
      opts.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), {once: true});
      entry.resolve = resolve;
    });
  }
  return Promise.resolve(new Response('{}', {status: 200, headers: {'content-type': 'application/json'}}));
};
const asks = cand.askRegistry((body, o) => cand.fillOptions(body, o));
const a = asks.held('panel', 's1', () => ({workspace_id: 'w1', shift_id: 's1'})).final.catch(e => e.code);
const fix = asks.held('fix', 's9', () => ({workspace_id: 'w1', shift_id: 's9'})).final.catch(e => e.code);
await waitForPosts(2);
// Rapid click to another session on the panel aborts s1 immediately without touching fix's s9.
const b = asks.held('panel', 's2', () => ({workspace_id: 'w1', shift_id: 's2'})).final.catch(e => e.code);
await waitForPosts(3);
const afterSwitch = {s1Aborted: posts[0].aborted, fixAborted: posts[1].aborted, s2Aborted: posts[2].aborted, aErr: await a};
// Closing the panel aborts s2 immediately while fix stays alive.
asks.stop('panel');
const afterStop = {s2Aborted: posts[2].aborted, fixAborted: posts[1].aborted, bErr: await b};
// Sign-out / reset aborts fix immediately too.
asks.reset();
const afterReset = {fixAborted: posts[1].aborted, fixErr: await fix};
console.log(JSON.stringify({count: posts.length, afterSwitch, afterStop, afterReset}));
""")
    assert got == {
        'count': 3,
        'afterSwitch': {'s1Aborted': True, 'fixAborted': False, 's2Aborted': False, 'aErr': 'STOPPED'},
        'afterStop': {'s2Aborted': True, 'fixAborted': False, 'bErr': 'STOPPED'},
        'afterReset': {'fixAborted': True, 'fixErr': 'STOPPED'},
    }


FRAGMENT_DOM = (
    r"class Frag extends N{constructor(){super('#fragment');}"
    r"prepend(...ns){for(const n of [...ns].reverse()){if(typeof n==='string')continue;n.remove();n.parentElement=this;this.kids.unshift(n);}}"
    r"cloneNode(deep){const c=new Frag();if(deep)for(const k of this.kids)c.append(k.cloneNode(true));return c;}}"
    r"N.prototype.cloneNode=function(deep){const c=this instanceof HTMLOptionElement?new HTMLOptionElement(this.textContent,this.value)"
    r":this instanceof HTMLOptGroupElement?new HTMLOptGroupElement('optgroup'):new N(this.tag);"
    r"c.attrs={...this.attrs};c.dataset={...this.dataset};c.disabled=this.disabled;c.hidden=this.hidden;c.selected=this.selected;c.label=this.label;"
    r"if(deep)for(const k of this.kids)c.append(k.cloneNode(true));return c;};"
    r"const origAppend=N.prototype.append;"
    r"N.prototype.append=function(...ns){for(const n of ns){if(n instanceof Frag)origAppend.apply(this,[...n.kids]);else origAppend.call(this,n);}};"
    r"document.createDocumentFragment=()=>new Frag();"
)


def test_people_picker_clones_single_option_template_and_aborts_stale_searches(client_modules):
    picker_js = json.dumps((client_modules / 'picker.js').as_uri())
    result = mod_node(client_modules, 'people_picker.js', FAKE_DOM + CLICKS + NOTE_DOM + SELECT_DOM + FRAGMENT_DOM + (
        f"const picker = await import({picker_js});"
        "let optionCreates = 0, cloneCalls = 0;"
        "const baseCreate = document.createElement;"
        "document.createElement = t => { if (t === 'option') optionCreates++; return baseCreate(t); };"
        "const baseClone = Frag.prototype.cloneNode;"
        "Frag.prototype.cloneNode = function(deep) { cloneCalls++; return baseClone.call(this, deep); };"
        "const people = Array.from({length: 120}, (_, i) => ({id: 'p' + i, name: 'Synthetic Person ' + String(i).padStart(3, '0')}));"
        "const searchSignals = [], searchWaiters = [];"
        "const waitForSearches = n => searchSignals.length >= n ? Promise.resolve() : new Promise((resolve, reject) => {"
        "  const timer = setTimeout(() => reject(new Error(`Timed out waiting for ${n} search requests (saw ${searchSignals.length})`)), 5000);"
        "  searchWaiters.push({n, resolve, timer});"
        "});"
        "globalThis.fetch = (url, opts = {}) => {"
        "  const q = new URLSearchParams(url.split('?')[1]).get('q') || '';"
        "  if (!q) return Promise.resolve(new Response(JSON.stringify({people, sharing: true, has_more: false, saved_people: {'saved-1': 'Synthetic Former'}})));"
        "  const rec = {q, aborted: false};"
        "  opts.signal?.addEventListener('abort', () => { rec.aborted = true; });"
        "  searchSignals.push(rec);"
        "  for (let i = searchWaiters.length - 1; i >= 0; i--) {"
        "    if (searchSignals.length >= searchWaiters[i].n) { const w = searchWaiters.splice(i, 1)[0]; clearTimeout(w.timer); w.resolve(); }"
        "  }"
        "  return new Promise((resolve, reject) => {"
        "    opts.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), {once: true});"
        "    rec.finish = () => resolve(new Response(JSON.stringify({people: [{id: 'r-' + q, name: 'Remote ' + q, ambiguous: false}], sharing: true, has_more: false})));"
        "  });"
        "};"
        "const scope = m.peoplePickerScope('ws1', undefined, 'sh1');"
        # 6 fields (3 participant rows x Participant + Named supervisor)
        "const fields = ["
        "  scope.picker('Participant', {value: 'p0'}),"
        "  scope.picker('Named supervisor', {value: 'p1', required: false}),"
        "  scope.picker('Participant', {value: 'p2'}),"
        "  scope.picker('Named supervisor', {value: '', required: false}),"
        "  scope.picker('Participant', {value: 'saved-1', saved: {value: 'saved-1', label: 'Unavailable record'}}),"
        "  scope.picker('Named supervisor', {value: 'p3', required: false}),"
        "];"
        "optionCreates = 0; cloneCalls = 0;"
        "await scope.load('2026-10-06');"
        "const vals = fields.map(f => [f.input.value, f.input.options.length]);"
        # Rapid search on field 0: second search immediately aborts first; dispose aborts second.
        "const lookup = picker.lookupFor(fields[0].input);"
        "const r1 = lookup('Al').catch(() => 'aborted');"
        "const r2 = lookup('Alice').catch(() => 'aborted');"
        "await waitForSearches(2);"
        "const firstAborted = searchSignals[0].aborted, secondAlive = !searchSignals[1].aborted;"
        "fields[0].dispose();"
        "const secondAbortedAfterDispose = searchSignals[1].aborted;"
        "console.log(JSON.stringify({optionCreates, cloneCalls, vals, firstAborted, secondAlive, secondAbortedAfterDispose, r1: await r1, r2: await r2}));"
        "process.exit(0);"
    ))
    # 120 options built ONCE for the template (+ 1 hidden placeholder + 3 optional blank options = ~124),
    # NEVER 6 * 120 = 720 option creations!
    assert result['optionCreates'] <= 130, result
    assert result['cloneCalls'] == 6, result
    assert result['vals'] == [
        ['p0', 120],
        ['p1', 121],
        ['p2', 120],
        ['', 121],
        ['saved-1', 121],  # 120 local + 1 search-only saved nonmember
        ['p3', 121],
    ]
    assert result['firstAborted'] is True
    assert result['secondAlive'] is True
    assert result['secondAbortedAfterDispose'] is True


def test_superseded_people_picker_search_never_shows_error_or_clears_newer_results(client_modules):
    """Verify through the real picker.ts openPicker + peoplePickerScope selectSearch flow that an aborted earlier
    search never shows 'Could not search' / 'Couldn’t load' and never clears the newer search's results."""
    run_dom(client_modules, r"""
const {peoplePickerScope} = await mod('people_picker.js');
const {openPicker, lookupFor} = await mod('picker.js');
globalThis.HTMLSelectElement = class extends N {};
globalThis.HTMLOptionElement = class extends N {
  constructor(text = '', value = '') { super('option'); this.textContent = text; this.label = text; this.value = String(value); }
};
globalThis.HTMLOptGroupElement = class extends N {};
globalThis.Option = globalThis.HTMLOptionElement;
const baseCreate = document.createElement;
document.createElement = t => {
  if (t === 'select') return new HTMLSelectElement('select');
  if (t === 'option') return new HTMLOptionElement();
  if (t === 'optgroup') return new HTMLOptGroupElement('optgroup');
  return baseCreate(t);
};
Object.defineProperty(HTMLSelectElement.prototype, 'options', {get() { return this.kids.filter(k => k.tag === 'option'); }});
Object.defineProperty(HTMLSelectElement.prototype, 'selectedOptions', {get() { return this.options.filter(o => o.value === this.value).slice(0, 1); }});
HTMLSelectElement.prototype.add = function(o) { this.append(o); };
HTMLSelectElement.prototype.prepend = function(o) { o.remove(); o.parentElement = this; this.kids.unshift(o); };
N.prototype.focus = function() { document.activeElement = this; };
N.prototype.scrollIntoView = function() {};
N.prototype.getBoundingClientRect = () => ({top: 20, left: 20, bottom: 50, right: 220, width: 200, height: 30});
globalThis.innerWidth = 1280; globalThis.innerHeight = 900;
globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
globalThis.localStorage = {getItem: () => null, setItem() {}};

const searches = [], searchWaiters = [];
const waitForSearch = n => searches.length >= n ? Promise.resolve() : new Promise((resolve, reject) => {
  const timer = globalThis.setTimeout(() => reject(new Error(`Timed out waiting for search #${n} (saw ${searches.length})`)), 5000);
  searchWaiters.push({n, resolve, timer});
});
const waitUntil = (pred, label) => new Promise((resolve, reject) => {
  const deadline = globalThis.setTimeout(() => reject(new Error(`Timed out waiting for ${label}`)), 5000);
  const check = () => {
    if (pred()) { globalThis.clearTimeout(deadline); resolve(); }
    else globalThis.setTimeout(check, 2);
  };
  check();
});
globalThis.fetch = (url, opts = {}) => {
  const q = new URLSearchParams(String(url).split('?')[1]).get('q') || '';
  if (!q) return Promise.resolve(json({people: [{id: 'l1', name: 'Synthetic Local'}], sharing: true, has_more: false}));
  const entry = {q, aborted: false};
  opts.signal?.addEventListener('abort', () => { entry.aborted = true; });
  searches.push(entry);
  for (let i = searchWaiters.length - 1; i >= 0; i--) {
    if (searches.length >= searchWaiters[i].n) {
      const w = searchWaiters.splice(i, 1)[0];
      globalThis.clearTimeout(w.timer);
      w.resolve();
    }
  }
  return new Promise((resolve, reject) => {
    entry.resolve = () => resolve(json({people: [{id: 'r-' + q, name: 'Remote ' + q, ambiguous: false}], sharing: true, has_more: false}));
    entry.rejectAbort = () => reject(new DOMException('Aborted', 'AbortError'));
  });
};

// Drive lookup debounce deterministically so we can test out-of-order rejection after the newer search settles.
const pendingTimers = [];
const realSetTimeout = window.setTimeout, realClearTimeout = window.clearTimeout;
window.setTimeout = (fn, ms) => { const id = pendingTimers.length + 1; pendingTimers.push({id, fn, ms, cleared: false}); return id; };
window.clearTimeout = id => { const t = pendingTimers.find(x => x.id === id); if (t) t.cleared = true; };
const flushLookupTimers = () => {
  for (const t of pendingTimers.splice(0)) if (!t.cleared && t.ms === 150) t.fn();
};

const scope = peoplePickerScope('ws1');
const field = scope.picker('Participant', {value: 'l1'});
main.append(field.wrap);
await scope.load('2026-10-06');

const lookup = lookupFor(field.input);
assert.ok(lookup, 'selectSearch lookup must be registered');
const close = openPicker(field.input, field.wrap, {
  label: 'Participant',
  choices: [{value: 'l1', label: 'Synthetic Local'}],
  multiple: false,
  selected: new Set(['l1']),
  onPick() {},
  lookup,
  lookupMore: true,
});
const searchInput = field.wrap.querySelector('input[type="search"]');
assert.ok(searchInput, 'picker search input rendered');

// 1. User types 'Al' -> request 1 starts.
searchInput.value = 'Al';
searchInput.dispatchEvent(new Event('input', {bubbles: true}));
flushLookupTimers();
await waitForSearch(1);
assert.equal(searches[0].q, 'Al');
assert.equal(searches[0].aborted, false);

// 2. User types 'Alice' -> request 2 starts and immediately aborts request 1.
searchInput.value = 'Alice';
searchInput.dispatchEvent(new Event('input', {bubbles: true}));
flushLookupTimers();
await waitForSearch(2);
assert.equal(searches[0].aborted, true, 'superseded search must be aborted');
assert.equal(searches[1].aborted, false);

// 3. Newer search ('Alice') resolves FIRST, then the aborted older search ('Al') rejects LATE.
searches[1].resolve();
await waitUntil(() => /Remote Alice/.test(field.wrap.querySelector('.picker').textContent), 'Remote Alice result');
searches[0].rejectAbort();
await settle();

const panelText = field.wrap.querySelector('.picker').textContent;
assert.match(panelText, /Remote Alice/, 'newer search results must remain visible');
assert.doesNotMatch(panelText, /Could not search|Couldn.?t load/i, 'aborted earlier search must never show a load/search error');

// 4. Typing a short query below search minimum aborts any active search without error.
searchInput.value = 'Al';
searchInput.dispatchEvent(new Event('input', {bubbles: true}));
flushLookupTimers();
await waitForSearch(3);
searchInput.value = 'A';
searchInput.dispatchEvent(new Event('input', {bubbles: true}));
flushLookupTimers();
await waitUntil(() => searches[2].aborted, 'short query abort of search #3');
searches[2].rejectAbort();
await settle();
assert.doesNotMatch(field.wrap.querySelector('.picker').textContent, /Could not search|Couldn.?t load/i);

close();
window.setTimeout = realSetTimeout; window.clearTimeout = realClearTimeout;
""")


def test_draft_impact_isolates_concurrent_forms_and_skips_duplicate_supervisors_ready(client_modules):
    run_dom(client_modules, r"""
const {draftImpact} = await mod('draft_impact.js');
const formA = document.createElement('form'), formB = document.createElement('form');
main.append(formA, formB);
formA.checkValidity = formA.reportValidity = () => true;
formB.checkValidity = formB.reportValidity = () => true;
const calls = [], callWaiters = [];
const waitForPreview = n => calls.length >= n ? Promise.resolve() : new Promise((resolve, reject) => {
  const timer = globalThis.setTimeout(() => reject(new Error(`Timed out waiting for preview #${n} (saw ${calls.length})`)), 5000);
  callWaiters.push({n, resolve, timer});
});
const waitUntil = (pred, label) => new Promise((resolve, reject) => {
  const deadline = globalThis.setTimeout(() => reject(new Error(`Timed out waiting for ${label}`)), 5000);
  const check = () => {
    if (pred()) { globalThis.clearTimeout(deadline); resolve(); }
    else globalThis.setTimeout(check, 2);
  };
  check();
});
const gateA1 = hold(), gateA2 = hold(), gateB = hold();
let shiftA = 's1';
globalThis.fetch = async (path, opts = {}) => {
  if (!String(path).includes('/api/planner/preview')) throw new Error('Unexpected fetch: ' + path);
  const body = JSON.parse(opts.body);
  const entry = {shift: body.payload.shift_id, aborted: false};
  opts.signal?.addEventListener('abort', () => { entry.aborted = true; });
  calls.push(entry);
  for (let i = callWaiters.length - 1; i >= 0; i--) {
    if (calls.length >= callWaiters[i].n) {
      const w = callWaiters.splice(i, 1)[0];
      globalThis.clearTimeout(w.timer);
      w.resolve();
    }
  }
  const gate = calls.length === 1 ? gateA1 : calls.length === 2 ? gateB : gateA2;
  const res = await gate.promise;
  if (entry.aborted) throw new DOMException('Aborted', 'AbortError');
  return res;
};
draftImpact(formA, ctx, () => ({kind: 'shift.update', expected_revision: 1, payload: {workspace_id: 'w1', shift_id: shiftA}}), false);
draftImpact(formB, ctx, () => ({kind: 'shift.update', expected_revision: 1, payload: {workspace_id: 'w1', shift_id: 's2'}}), true);
const calcA = formA.querySelectorAll('button').find(b => b.textContent === 'Calculate draft impact');
const calcB = formB.querySelectorAll('button').find(b => b.textContent === 'Calculate draft impact');

// 1. Two forms open concurrently: starting formB's preview MUST NOT cancel formA's in-flight preview.
calcA.click(); await waitForPreview(1);
calcB.click(); await waitForPreview(2);
assert.equal(calls.length, 2);
assert.equal(calls[0].aborted, false, 'formB preview must not abort formA preview');
assert.equal(calls[1].aborted, false);

// Both complete cleanly instead of leaving formA stuck on "Calculating from current server inputs".
const okPreview = fp => json({source_fingerprint: fp, impact: {counts: {added: 0, removed: 0, changed: 1}, changes: []},
  validation: {valid: true, error_count: 0, findings: []}});
gateB.send(okPreview('fp-b'));
gateA1.send(okPreview('fp-a1'));
await waitUntil(() => /Not saved yet/.test(formA.textContent) && /Not saved yet/.test(formB.textContent), 'both preview banners');
assert.doesNotMatch(formA.textContent, /Calculating from current server inputs/);

// 2. Firing supervisors-ready on formB when its preview is already captured must NOT schedule a duplicate preview.
const origSetTimeout = window.setTimeout;
let scheduled = 0;
window.setTimeout = (fn, ms) => { scheduled++; return origSetTimeout(fn, ms); };
formB.dispatchEvent(new Event('supervisors-ready'));
window.setTimeout = origSetTimeout;
assert.equal(scheduled, 0, 'supervisors-ready must not reschedule preview when current values are already captured');

// 3. Editing formA while its own new preview is in flight DOES abort formA's own preview.
shiftA = 's1-edited';
formA.dispatchEvent(new Event('input', {bubbles: true}));
calcA.click(); await waitForPreview(3);
assert.equal(calls[2].aborted, false);
formA.dispatchEvent(new Event('input', {bubbles: true}));
assert.equal(calls[2].aborted, true, 'editing formA must still abort formA own preview');
gateA2.send(okPreview('fp-a2'));
await settle();
""")


def test_draft_impact_reconcile_retry_is_not_cancelled_by_another_form_preview(client_modules):
    run_dom(client_modules, r"""
const {draftImpact} = await mod('draft_impact.js');
const formA = document.createElement('form'), formB = document.createElement('form');
main.append(formA, formB);
formA.checkValidity = formA.reportValidity = () => true;
formB.checkValidity = formB.reportValidity = () => true;

const previewSignals = [], commandRevisions = [], previewWaiters = [];
const waitForPreview = n => previewSignals.length >= n ? Promise.resolve() : new Promise((resolve, reject) => {
  const timer = globalThis.setTimeout(() => reject(new Error(`Timed out waiting for preview #${n} (saw ${previewSignals.length})`)), 5000);
  previewWaiters.push({n, resolve, timer});
});
const reconcilePreviewGate = hold();
globalThis.fetch = async (path, opts = {}) => {
  const url = String(path);
  if (url.includes('/api/workspaces/w1?view=compact')) {
    return json({workspace: {id: 'w1', status: 'draft', revision: 5}});
  }
  if (url.includes('/api/planner/preview')) {
    const body = JSON.parse(opts.body);
    const rec = {shift: body.payload.shift_id, rev: body.expected_revision, aborted: false};
    opts.signal?.addEventListener('abort', () => { rec.aborted = true; });
    previewSignals.push(rec);
    for (let i = previewWaiters.length - 1; i >= 0; i--) {
      if (previewSignals.length >= previewWaiters[i].n) {
        const w = previewWaiters.splice(i, 1)[0];
        globalThis.clearTimeout(w.timer);
        w.resolve();
      }
    }
    if (body.payload.shift_id === 's1') {
      await reconcilePreviewGate.promise;
      if (rec.aborted) throw new DOMException('Aborted', 'AbortError');
      return json({source_fingerprint: 'fp-reconciled-5', impact: {counts: {added: 0, removed: 0, changed: 1}, changes: []},
        validation: {valid: true, error_count: 0, warning_count: 0, findings: []}});
    }
    return json({source_fingerprint: 'fp-b', impact: {counts: {added: 0, removed: 0, changed: 1}, changes: []},
      validation: {valid: true, error_count: 0, warning_count: 0, findings: []}});
  }
  if (url.includes('/api/commands')) {
    const body = JSON.parse(opts.body);
    commandRevisions.push(body.expected_revision);
    if (commandRevisions.length === 1) {
      return new Response(JSON.stringify({error: {code: 'STALE_REVISION', message: 'Stale revision'}}),
        {status: 409, headers: {'content-type': 'application/json'}});
    }
    return json({workspace: {id: 'w1', revision: 6}, shifts: [{id: 's1'}], removed_shift_ids: []});
  }
  throw new Error('Unexpected fetch: ' + url);
};

const saveA = draftImpact(formA, ctx, () => ({kind: 'shift.update', expected_revision: 4, payload: {workspace_id: 'w1', shift_id: 's1'}}), false);
draftImpact(formB, ctx, () => ({kind: 'shift.update', expected_revision: 5, payload: {workspace_id: 'w1', shift_id: 's2'}}), false);
const calcB = formB.querySelectorAll('button').find(b => b.textContent === 'Calculate draft impact');

// Start saveA -> hits 409 STALE_REVISION -> enters reconcileStaleDraft and awaits reconcile preview at rev 5.
const savePromise = saveA();
await waitForPreview(1);
assert.equal(previewSignals.length, 1);
assert.equal(previewSignals[0].shift, 's1');
assert.equal(previewSignals[0].rev, 5);
assert.equal(previewSignals[0].aborted, false);

// Another form runs a preview while formA's reconcile retry preview is in flight.
calcB.click();
await waitForPreview(2);
assert.equal(previewSignals.length, 2);
assert.equal(previewSignals[1].shift, 's2');
assert.equal(previewSignals[0].aborted, false, 'another form preview must never abort reconcileStaleDraft preview');

// Reconcile preview resolves and retries the command cleanly at revision 5 -> commits rev 6.
reconcilePreviewGate.send();
const saved = await savePromise;
assert.equal(saved.workspace.revision, 6);
assert.deepEqual(commandRevisions, [4, 5]);
""")


def test_app_lazy_build_print_data_and_memoized_session_test_equivalence(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    # 1. Verify buildPrintData is computed lazily inside buildExportPrintData and memoized in scheduleExport.
    assert 'buildExportPrintData = () => buildPrintData(' in source
    assert 'data: exportPrintData ??= (buildExportPrintData?.())' in source
    assert 'exportPrintData = buildPrintData(' not in source

    # 2. Verify memoized sessionTest produces identical results to an unmemoized reference while reducing activeOn calls.
    session_test_src = cut(source, r'\n(function sessionTest\(tree\) \{.*?\n\})\n')
    table_view_uri = json.dumps((client_modules / 'table_view.js').as_uri())
    got = node(f"const {{holdsForSomeone}} = await import({table_view_uri});" + r"""
let activeOnCalls = 0;
const activeOn = (r, day) => { activeOnCalls++; return !!r && !r.revoked && r.active !== false && (!r.starts_on || r.starts_on <= day) && (!r.ends_on || r.ends_on > day); };
const zone = () => 'UTC';
const toLocal = iso => iso;
const data = {
  locations: [{id: 'room1', parent_id: 'clinic1'}, {id: 'clinic1', parent_id: 'wing1'}, {id: 'wing1'}, {id: 'room2', parent_id: 'clinic2'}, {id: 'clinic2'}],
  services: [{id: 'sv1', mode: 'in_person'}, {id: 'sv2', mode: 'remote'}],
  people: Array.from({length: 20}, (_, i) => ({id: 'p' + i, tags: i % 3 === 0 ? ['senior'] : []})),
  memberships: Array.from({length: 20}, (_, i) => ({person_id: 'p' + i, category_id: i % 2 === 0 ? 'catA' : 'catB', starts_on: '2026-01-01', ends_on: '2027-01-01'})),
  programme_memberships: Array.from({length: 20}, (_, i) => ({person_id: 'p' + i, programme_id: i % 4 === 0 ? 'prog1' : 'prog2', starts_on: '2026-01-01', ends_on: '2027-01-01'})),
};
const rows = kind => data[kind] || [];
""" + session_test_src + r"""
const tree = {match: 'all', conditions: [
  {field: 'location_ids', op: 'in', values: ['wing1']},
  {field: 'category_ids', op: 'in', values: ['catA']},
  {field: 'weekday', op: 'in', values: ['0', '1', '2', '3', '4']},
]};
const shifts = Array.from({length: 200}, (_, i) => {
  const day = '2026-10-' + String(5 + (i % 7)).padStart(2, '0');
  return {
    id: 's' + i, start: day + 'T08:00:00Z', location_id: i % 2 === 0 ? 'room1' : 'room2',
    service_ids: [i % 2 === 0 ? 'sv1' : 'sv2'], assignment_type_id: 'ty1',
    participants: [{person_id: 'p' + (i % 10)}, {person_id: 'p' + ((i + 1) % 10)}],
  };
});
const fast = sessionTest(tree);
const kept = shifts.map(s => fast.keeps(s));
const keptCount = kept.filter(Boolean).length;
// Reference unmemoized check for exact equality:
const expected = shifts.map((s, i) => {
  const wd = (new Date(s.start.slice(0, 10) + 'T12:00:00Z').getUTCDay() + 6) % 7;
  const inWing = s.location_id === 'room1';
  const hasCatA = s.participants.some(p => Number(p.person_id.slice(1)) % 2 === 0);
  return inWing && hasCatA && wd <= 4;
});
console.log(JSON.stringify({equal: JSON.stringify(kept) === JSON.stringify(expected), keptCount, activeOnCalls}));
""")
    assert got['equal'] is True
    assert got['keptCount'] > 0
    # 10 people x 7 unique days = at most 70 memoized membership lookups (instead of 200 shifts x 2 participants x 2 evals = 800+).
    assert got['activeOnCalls'] <= 70, got


def test_leave_allowance_person_options(client_modules):
    """Count JS option construction, including a row added after opening. Each row still has the full native list."""
    from tests.test_client_empty_picker_next_steps import run

    got = run(client_modules, r"""
const {leaveAllowanceSettings}=await mod('leave_balances.js');
const people=Array.from({length:40},(_,i)=>({id:'p'+i,display_name:'Person '+i,short_code:'P'+i}));
people[1].display_name=people[0].display_name;
const leave_types=[{id:'annual',name:'Annual'}];
const allowances=people.slice(0,10).map(p=>({person_id:p.id,leave_type_id:'annual',starts_on:'2027-01-01',days:5}));
globalThis.fetch=async()=>json({configuration:{allowances}});
const created=[],create=document.createElement;
document.createElement=tag=>{const el=create(tag);if(tag==='option')created.push(el);return el;};
document.createDocumentFragment=()=>new N('#fragment');
N.prototype.cloneNode=function(deep){
  const copy=new N(this.tagName,this._t);
  copy.attrs={...this.attrs};copy.value=this.value;
  if(deep)copy.append(...this.kids.map(child=>child.cloneNode(true)));
  return copy;
};
const append=N.prototype.append;
N.prototype.append=function(...nodes){append.call(this,...nodes.flatMap(n=>n.tagName==='#FRAGMENT'?[...n.kids]:[n]));};
await leaveAllowanceSettings({...ctx,catalogues:{people,leave_types}});
const dlg=document.querySelector('dialog');
dlg.querySelectorAll('button').find(b=>b.textContent==='Add allowance').click();
const fields=dlg.querySelectorAll('select').filter(s=>s.attrs.name==='Person');
const choices=fields.map(s=>s.options.map(o=>o.value));
const last=fields.at(-1).options, named=id=>last.find(o=>o.value===id);
const built=created.filter(o=>o.value.startsWith('p')).length;
dlg.querySelectorAll('button').filter(b=>b.textContent==='Remove allowance').at(-1).click();
const remaining=dlg.querySelectorAll('select').filter(s=>s.attrs.name==='Person').length;
(await mod('dom.js')).closeDialogs();
people[2].display_name='Updated name';
await leaveAllowanceSettings({...ctx,catalogues:{people,leave_types}});
const reopened=document.querySelector('dialog').querySelectorAll('option').find(o=>o.value==='p2');
console.log(JSON.stringify({
  built,remaining,reopened:reopened.textContent,
  values:fields.map(s=>s.value),
  complete:choices.every(list=>list.length===41&&list[0]===''&&people.every(p=>list.includes(p.id))),
  labels:[last[0].textContent,named('p0').textContent,named('p1').textContent],
  hint:named('p2').getAttribute('data-hint'),
  rank:['data-group','data-group-order'].map(attr=>named('p2').getAttribute(attr)),failures
}));process.exit(0);
""")
    assert got == {
        'built': 40, 'remaining': 10, 'reopened': 'Updated name',
        'values': [f'p{i}' for i in range(10)] + [''], 'complete': True,
        'labels': ['Everyone', 'Person 0 · P0', 'Person 0 · P1'], 'hint': 'P2', 'rank': ['No rank', '0'], 'failures': [],
    }, got
