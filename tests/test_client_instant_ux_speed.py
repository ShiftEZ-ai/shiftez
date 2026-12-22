"""Lane I speed & cancellation guards (Refs #1227):
- Slot-based AbortController cancellation in api.ts (latestSignal, abortSlot, leavePage, clearSessionState, awaitJob).
- Immediate POST & job-wait cancellation in candidates.ts (fillOptions + askRegistry).
- Single DocumentFragment <option> template cloning + search AbortController in people_picker.ts.
- Cross-form preview abort & duplicate supervisors-ready suppression in draft_impact.ts.
- Lazy buildPrintData, memoized sessionTest facts, and in-place grid chip patch/rollback/reconcile in app.ts.

All assertions lock in work done (DOM creation counts, evaluation counts, signal aborts) and exact behavioural equality
rather than wall-clock time."""
import json
import re
import subprocess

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
const posts = [];
globalThis.fetch = (url, opts = {}) => {
  const s = String(url);
  if (s === '/health/service') return Promise.resolve(new Response('', {status: 200}));
  if (s.startsWith('/api/planner/fill-options')) {
    const entry = {body: JSON.parse(opts.body), signal: opts.signal, aborted: false};
    opts.signal?.addEventListener('abort', () => { entry.aborted = true; });
    posts.push(entry);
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
await new Promise(r => setTimeout(r, 10));
// Rapid click to another session on the panel aborts s1 immediately without touching fix's s9.
const b = asks.held('panel', 's2', () => ({workspace_id: 'w1', shift_id: 's2'})).final.catch(e => e.code);
await new Promise(r => setTimeout(r, 10));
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
        "const searchSignals = [];"
        "globalThis.fetch = (url, opts = {}) => {"
        "  const q = new URLSearchParams(url.split('?')[1]).get('q') || '';"
        "  if (!q) return Promise.resolve(new Response(JSON.stringify({people, sharing: true, has_more: false, saved_people: {'saved-1': 'Synthetic Former'}})));"
        "  const rec = {q, aborted: false};"
        "  opts.signal?.addEventListener('abort', () => { rec.aborted = true; });"
        "  searchSignals.push(rec);"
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
        "await new Promise(r => setTimeout(r, 0));"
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


def test_draft_impact_aborts_prior_form_preview_and_skips_duplicate_supervisors_ready(client_modules):
    run_dom(client_modules, r"""
const {draftImpact} = await mod('draft_impact.js');
const formA = document.createElement('form'), formB = document.createElement('form');
main.append(formA, formB);
formA.checkValidity = formA.reportValidity = () => true;
formB.checkValidity = formB.reportValidity = () => true;
const calls = [];
let holdFirst = hold();
globalThis.fetch = async (path, opts = {}) => {
  if (!String(path).includes('/api/planner/preview')) throw new Error('Unexpected fetch: ' + path);
  const entry = {body: JSON.parse(opts.body), aborted: false};
  opts.signal?.addEventListener('abort', () => { entry.aborted = true; });
  calls.push(entry);
  if (calls.length === 1) {
    return holdFirst.promise.then(r => { if (entry.aborted) throw new DOMException('Aborted', 'AbortError'); return r; });
  }
  return json({source_fingerprint: 'fp-b', impact: {counts: {added: 0, removed: 0, changed: 1}, changes: []},
    validation: {valid: true, error_count: 0, findings: []}});
};
draftImpact(formA, ctx, () => ({kind: 'shift.update', expected_revision: 1, payload: {workspace_id: 'w1', shift_id: 's1'}}), false);
draftImpact(formB, ctx, () => ({kind: 'shift.update', expected_revision: 1, payload: {workspace_id: 'w1', shift_id: 's2'}}), true);
const calcA = formA.querySelectorAll('button').find(b => b.textContent === 'Calculate draft impact');
const calcB = formB.querySelectorAll('button').find(b => b.textContent === 'Calculate draft impact');

// Start a slow preview on form A, then open/calculate on form B -> form A's preview aborts immediately.
calcA.click(); await settle();
assert.equal(calls.length, 1);
assert.equal(calls[0].aborted, false);
calcB.click(); await settle();
assert.equal(calls.length, 2);
assert.equal(calls[0].aborted, true, 'new editor preview must abort stale preview from prior editor');
assert.equal(calls[1].aborted, false);

// Firing supervisors-ready when formB already has a captured preview must NOT fire a duplicate preview.
const origSetTimeout = window.setTimeout;
let scheduled = 0;
window.setTimeout = (fn, ms) => { scheduled++; return origSetTimeout(fn, ms); };
formB.dispatchEvent(new Event('supervisors-ready'));
window.setTimeout = origSetTimeout;
assert.equal(scheduled, 0, 'supervisors-ready must not reschedule preview when current values are already captured');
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


def test_in_place_grid_chip_patch_rollback_and_reconcile(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    dom_uri = json.dumps((client_modules / 'dom.js').as_uri())
    person_uri = json.dumps((client_modules / 'person_label.js').as_uri())
    replace_fn = cut(source, r'\n(function replacePairClause\([^\n]*\{.*?\n\})\n')
    patch_fn = cut(source, r'\n(function patchGridShiftChips\([^\n]*\{.*?\n\})\n')
    rollback_fn = cut(source, r'\n(function rollbackGridShiftChips\([^\n]*\{.*?\n\})\n')
    tail_const = re.search(r'const GRID_LABEL_TAIL = .*?;', source).group(0)
    got = node(
        f"const {{pairWords}} = await import({dom_uri}); const {{fullNameOf}} = await import({person_uri});"
        + r"""
const CSS = {escape: s => s};
const pendingGridPatches = new Map();
let workspaceId = 'w1', plannerMemo = null;
const scheduleCache = {drafts: new Map()};
const peopleList = [
  {id: 'tr1', display_name: 'Trainee One'},
  {id: 'sup1', display_name: 'Dr Old'},
  {id: 'sup2', display_name: 'Dr New'},
  {id: 'sup3', display_name: 'Dr Final'},
];
const rows = kind => kind === 'people' ? peopleList : [];
const makeChip = (shift, person, label) => {
  const attrs = {'aria-label': label};
  const styleWrites = [];
  return {
    isConnected: true,
    dataset: {shift, person},
    style: new Proxy({}, {set(_, k, v) { styleWrites.push([k, v]); return true; }}),
    styleWrites,
    getAttribute: k => attrs[k] ?? null,
    setAttribute: (k, v) => { attrs[k] = String(v); },
    removeAttribute: k => { delete attrs[k]; },
  };
};
const traineeChip = makeChip('s1', 'tr1', 'Trainee One, Clinic 08:00–12:00, trainee, with Dr Old, breaks a rule: rest');
const sup1Chip = makeChip('s1', 'sup1', 'Dr Old, Clinic 08:00–12:00, supervisor, supervising Trainee One');
const sup2Chip = makeChip('s1', 'sup2', 'Dr New, Clinic 08:00–12:00, supervisor');
const chips = [traineeChip, sup1Chip, sup2Chip];
globalThis.document = {
  getElementById: id => id === 'schedule-view' ? {querySelectorAll: () => chips} : null,
};
"""
        + tail_const + "\n" + replace_fn + "\n" + patch_fn + "\n" + rollback_fn + r"""
const before = [
  {person_id: 'tr1', supervisor_person_id: 'sup1'},
  {person_id: 'sup1', supervisor_person_id: null},
  {person_id: 'sup2', supervisor_person_id: null},
];
const optimistic = [
  {person_id: 'tr1', supervisor_person_id: 'sup2'},
  {person_id: 'sup1', supervisor_person_id: null},
  {person_id: 'sup2', supervisor_person_id: null},
];
const confirmed = [
  {person_id: 'tr1', supervisor_person_id: 'sup3'},
  {person_id: 'sup1', supervisor_person_id: null},
  {person_id: 'sup2', supervisor_person_id: null},
];
const snap = () => chips.map(c => [c.dataset.person, c.getAttribute('aria-label'), c.getAttribute('data-saving'), c.styleWrites.length]);

// 1. Optimistic pending patch updates labels immediately and marks data-saving with zero inline styles.
patchGridShiftChips('s1', optimistic, {before, pending: true});
const afterOptimistic = snap();

// 2. Rollback on 503/refusal restores exact prior labels and clears data-saving.
rollbackGridShiftChips('s1');
const afterRollback = snap();

// 3. Optimistic patch followed by server confirmation reconciles cleanly and clears data-saving.
patchGridShiftChips('s1', optimistic, {before, pending: true});
patchGridShiftChips('s1', confirmed);
const afterConfirm = snap();

console.log(JSON.stringify({afterOptimistic, afterRollback, afterConfirm, pendingLeft: pendingGridPatches.size}));
""")
    assert got['afterOptimistic'] == [
        ['tr1', 'Trainee One, Clinic 08:00–12:00, trainee, with Dr New, breaks a rule: rest', 'true', 0],
        ['sup1', 'Dr Old, Clinic 08:00–12:00, supervisor', 'true', 0],
        ['sup2', 'Dr New, Clinic 08:00–12:00, supervisor, supervising Trainee One', 'true', 0],
    ]
    assert got['afterRollback'] == [
        ['tr1', 'Trainee One, Clinic 08:00–12:00, trainee, with Dr Old, breaks a rule: rest', None, 0],
        ['sup1', 'Dr Old, Clinic 08:00–12:00, supervisor, supervising Trainee One', None, 0],
        ['sup2', 'Dr New, Clinic 08:00–12:00, supervisor', None, 0],
    ]
    assert got['afterConfirm'] == [
        ['tr1', 'Trainee One, Clinic 08:00–12:00, trainee, with Dr Final, breaks a rule: rest', None, 0],
        ['sup1', 'Dr Old, Clinic 08:00–12:00, supervisor', None, 0],
        ['sup2', 'Dr New, Clinic 08:00–12:00, supervisor', None, 0],
    ]
    assert got['pendingLeft'] == 0
