"""Lane I PR 2 deterministic tests (Refs #1227):
- Instant optimistic Save-to-grid (forms.ts + draft_impact.ts + optimistic_grid.ts + planner_week.ts):
  visible text/team-box grouping AND accessible aria-label update immediately on Save with honest
  Saving... / ', saving' indicators (zero inline styles), Submit/save-state remain honest, 200 OK
  clears saving markers and keeps confirmed state, and 503/409/422 errors roll back byte-for-byte.
- supervisor_options.ts O(1) peopleById Map lookup + per-form latestSignal abort isolation.

All async coordination uses deterministic promise arrival gates (no fixed settle/setTimeout waits)."""
import json

import pytest

from tests.test_client_read_recovery import run as run_dom


GRID_AND_FORM_PRELUDE = r"""
const baseMatches = N.prototype.matches;
N.prototype.matches = function(s) {
  return s.split(',').some(p => {
    p = p.trim();
    if (/^h[1-6]$/.test(p)) return this.tagName === p.toUpperCase();
    if (p.startsWith(':scope>')) p = p.slice(7);
    if (p.startsWith(':is(') && p.endsWith(')')) return this.matches(p.slice(4, -1));
    return baseMatches.call(this, p);
  });
};
const textVal = Object.getOwnPropertyDescriptor(N.prototype, 'value');
Object.defineProperty(N.prototype, 'value', {
  configurable: true,
  get() {
    if (this.tagName !== 'SELECT') return textVal.get.call(this);
    const o = this.querySelectorAll('option');
    return this._v !== undefined ? this._v : (o.find(x => x.selected) || o[0])?.value ?? '';
  },
  set(v) {
    if (this.tagName !== 'SELECT') return textVal.set.call(this, v);
    this._v = this.querySelectorAll('option').some(x => x.value === String(v)) ? String(v) : '';
  },
});
Object.defineProperty(N.prototype, 'selectedOptions', {
  configurable: true,
  get() { return this.querySelectorAll('option').filter(x => x.value === this.value).slice(0, 1); },
});
Object.defineProperty(N.prototype, 'childNodes', {
  configurable: true,
  get() { return [...this.kids]; },
});
N.prototype.focus = function() { document.activeElement = this; };
N.prototype.scrollIntoView = function() {};
N.prototype.getBoundingClientRect = () => ({top: 20, left: 20, bottom: 50, right: 220, width: 200, height: 30});
globalThis.CSS = {escape: s => String(s)};
globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
globalThis.MutationObserver = class { observe() {} disconnect() {} };
globalThis.localStorage = {getItem: () => null, setItem() {}};
globalThis.innerWidth = 1440; globalThis.innerHeight = 900;
ctx.me.identity_id = 'id1'; ctx.me.department = {id: 'dep1'}; ctx.me.roles = ['coordinator'];
ctx.permits = () => true;
const deferred = () => { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b; }); return {promise, resolve, reject}; };
const withTimeout = (promise, label, diag = () => '') => new Promise((resolve, reject) => {
  const timer = globalThis.setTimeout(() => reject(new Error(`Timed out waiting for ${label}${diag() ? ': ' + diag() : ''}`)), 5000);
  promise.then(v => { globalThis.clearTimeout(timer); resolve(v); }, e => { globalThis.clearTimeout(timer); reject(e); });
});
const waitEvent = (target, name, pred = () => true, label = name, diag = () => '') => withTimeout(new Promise(resolve => {
  const on = e => { if (!pred(e)) return; target.removeEventListener(name, on); resolve(e); };
  target.addEventListener(name, on);
}), label, diag);
"""


def test_optimistic_save_updates_visible_team_box_and_aria_honestly_then_confirms(client_modules):
    run_dom(client_modules, GRID_AND_FORM_PRELUDE + r"""
const {shiftForm} = await mod('forms.js');
const {scheduleView} = await mod('planner_tools.js');

const at = {start: '2026-10-04T06:00:00Z', end: '2026-10-04T10:00:00Z'};
const row = (id, person_id, participation, supervisor_person_id, extra = {}) => ({
  id, revision: 1, person_id, participation, supervisor_person_id,
  fixed: false, overtime: false, team_lead: false, segments: [], ...at, ...extra,
});
const shift = {
  id: 's1', assignment_type_id: 'ty', location_id: 'lo', service_ids: ['sv'], attributes: {},
  cancelled: false, locked: false, type_snapshot: {name: 'Synthetic clinic', definition: {}},
  ...at,
  participants: [
    row('a1', 'trainee', 'trainee', 'sup1'),
    row('a2', 'sup1', 'supervisor', null, {team_lead: true}),
    row('a3', 'sup2', 'supervisor', null),
  ],
};
const w = {id: 'w1', revision: 4, status: 'draft', starts_on: '2026-10-01', ends_on: '2026-11-01',
  validation_current: true, validation: {valid: true, error_count: 0, findings: [], coverage: []}};
ctx.catalogues = {
  people: [
    {id: 'trainee', display_name: 'Synthetic Trainee'},
    {id: 'sup1', display_name: 'Dr Old Sup'},
    {id: 'sup2', display_name: 'Dr New Sup'},
  ],
  assignment_types: [{id: 'ty', name: 'Synthetic clinic', definition: {}}],
  locations: [{id: 'lo', name: 'Room 1'}],
  services: [{id: 'sv', name: 'Clinic A'}],
  memberships: [],
};
const data = {workspace: w, shifts: [shift]};
const scheduleHost = document.createElement('div');
scheduleHost.id = 'schedule-view';
main.append(scheduleHost);
const period = {unit: 'week', days: ['2026-10-04', '2026-10-05', '2026-10-06', '2026-10-07', '2026-10-08', '2026-10-09', '2026-10-10'], weekStart: 6};
scheduleView(ctx, scheduleHost, data, {schema_version: 1, mode: 'week', search: '', location_id: null, assignment_type_id: null, person_id: null},
  'week', 'week', 0, () => {}, {
    name: p => p?.display_name || '', code: p => p?.display_name?.slice(0, 2) || '',
    details() {}, open: undefined, view() {}, dnd: n => n, proposal: null, editable: true, fresh: true,
    selected: new Set(), onSelect() {}, refresh: async () => {},
  }, period, false);

const findChip = person => scheduleHost.querySelectorAll('.pchip').find(n => n.dataset.shift === 's1' && n.dataset.person === person);
const findBoxOf = person => findChip(person)?.closest('.team-box');
assert.match(findChip('trainee').getAttribute('aria-label'), /with Dr Old Sup/);
assert.ok(findBoxOf('trainee') === findBoxOf('sup1'), 'initially trainee is visibly grouped inside Dr Old Sup team box');

const savingEvents = [], savedEvents = [];
window.addEventListener('rota-saving', e => savingEvents.push(e.detail?.kind));
window.addEventListener('rota-saved', e => savedEvents.push(e.detail));

const commandArrived = deferred(), commandGate = deferred(), refreshStarted = deferred();
globalThis.fetch = async (path, opts = {}) => {
  const url = String(path);
  if (url.startsWith('/api/time/resolve?')) return json({instant: new URLSearchParams(url.split('?')[1]).get('local') + ':00Z'});
  if (url.startsWith('/api/people-picker?')) {
    return json({people: ctx.catalogues.people.map(({id, display_name}) => ({id, name: display_name, ambiguous: false})), sharing: false, has_more: false});
  }
  if (url.includes('/api/planner/preview')) {
    return new Response(JSON.stringify({error: {code: 'DATABASE_READ_TIMEOUT', message: 'Busy'}}), {status: 503, headers: {'content-type': 'application/json'}});
  }
  if (url.includes('/api/commands')) {
    const parsed = JSON.parse(opts.body);
    commandArrived.resolve(parsed);
    await commandGate.promise;
    return json({
      workspace: {...w, revision: 5, validation_current: false, validation: {scope: 'command_changes', checking: true}},
      shifts: [{...shift, participants: parsed.payload.participants.map((p, i) => ({...p, id: 'a-new-' + i}))}],
      removed_shift_ids: [], shift_id: 's1',
    });
  }
  return json({});
};

let formConnectedAtRefresh = null;
ctx.refresh = () => { formConnectedAtRefresh = form.isConnected; refreshStarted.resolve(); return Promise.resolve(); };
shiftForm(ctx, data, shift);
const form = document.querySelectorAll('form').at(-1);
assert.ok(form && form.isConnected, 'session form opened');
const formDiag = () => `error=${JSON.stringify(form.querySelector('[aria-live="assertive"]')?.textContent || '')} supVal=${JSON.stringify(named(form, 'Named supervisor')?.value)}`;
await waitEvent(form, 'participants-changed', e => e.detail?.listSettled === true, 'people list settled', formDiag);
assert.equal(named(form, 'Named supervisor')?.value, 'sup1');
change(named(form, 'Named supervisor'), 'sup2');

// Click Save: command is held in flight behind commandGate.
form.dispatchEvent(new Event('submit'));
await withTimeout(commandArrived.promise, 'POST /api/commands', formDiag);

// 1. IMMEDIATELY while in flight: visible team-box grouping AND accessible aria-label BOTH updated AND honestly marked as saving!
const traineeInFlight = findChip('trainee');
assert.ok(traineeInFlight, 'trainee chip present in grid');
assert.ok(findBoxOf('trainee') === findBoxOf('sup2'), 'trainee visibly moved into Dr New Sup team box before server ack');
assert.ok(findBoxOf('trainee') !== findBoxOf('sup1'), 'trainee visibly left Dr Old Sup team box');
assert.match(traineeInFlight.textContent, /Saving…/, 'visible chip text must honestly say Saving…');
assert.match(traineeInFlight.getAttribute('aria-label'), /with Dr New Sup.*saving$/i, 'aria-label must show new supervisor and honestly end with ", saving"');
assert.equal(traineeInFlight.getAttribute('data-saving'), 'true');
assert.equal(traineeInFlight.getAttribute('aria-busy'), 'true');
assert.equal(traineeInFlight.classList.contains('is-saving'), true);
assert.equal(traineeInFlight.getAttribute('style'), null, 'strict CSP: zero inline styles');
assert.match(findBoxOf('sup2').getAttribute('aria-label'), /Dr New Sup supervising Synthetic Trainee.*saving$/i);
assert.equal(api.savingNow(), true, 'api save state must stay honestly saving until 200 OK');
assert.equal(api.ownSavingNow(), true, 'footer #save-state source must stay honestly saving until 200 OK');
assert.equal(api.savingWords(), 'Saving…');
assert.deepEqual(savingEvents, ['shift.update']);
assert.deepEqual(savedEvents, [], 'rota-saved must NOT fire before 200 OK');

// 2. Server confirms 200 OK: saving markers clear, confirmed state stays in grid, editor closes, check stays unconfirmed until authoritative check.
const formSaved = waitEvent(form, 'rota-form-saved', () => true, 'rota-form-saved', formDiag);
commandGate.resolve();
await Promise.all([formSaved, withTimeout(refreshStarted.promise, 'ctx.refresh after save', formDiag)]);

assert.equal(form.isConnected, false, 'editor closes immediately on 200 OK');
assert.equal(formConnectedAtRefresh, false, 'refresh starts after editor closes');
const traineeConfirmed = findChip('trainee');
assert.ok(findBoxOf('trainee') === findBoxOf('sup2'), 'trainee remains in Dr New Sup team box after 200 OK');
assert.match(traineeConfirmed.getAttribute('aria-label'), /with Dr New Sup/);
assert.doesNotMatch(traineeConfirmed.getAttribute('aria-label'), /saving/i, 'saving suffix cleared after 200 OK');
assert.doesNotMatch(traineeConfirmed.textContent, /Saving…/, 'visible Saving… badge cleared after 200 OK');
assert.equal(traineeConfirmed.getAttribute('data-saving'), null);
assert.equal(traineeConfirmed.classList.contains('is-saving'), false);
assert.equal(api.savingNow(), false);
assert.equal(api.ownSavingNow(), false);
assert.equal(savedEvents.length, 1);
assert.equal(savedEvents[0].kind, 'shift.update');
assert.equal(savedEvents[0].result.workspace.validation_current, false, 'Submit/check state remains non-current until authoritative check returns');
""")


@pytest.mark.parametrize(('status', 'code', 'message'), [
    (503, 'DATABASE_READ_TIMEOUT', 'The system is busy. Try again.'),
    (409, 'DOUBLE_BOOKED', 'Already assigned to another session at this time.'),
    (422, 'VALIDATION_ERROR', 'Mandatory rest rule cannot be bypassed.'),
])
def test_optimistic_save_rolls_back_exact_visible_and_aria_state_on_server_error(client_modules, status, code, message):
    run_dom(client_modules, f"const ERR_STATUS={status}, ERR_CODE={json.dumps(code)}, ERR_MSG={json.dumps(message)};" + GRID_AND_FORM_PRELUDE + r"""
const {shiftForm} = await mod('forms.js');
const {scheduleView} = await mod('planner_tools.js');

const at = {start: '2026-10-04T06:00:00Z', end: '2026-10-04T10:00:00Z'};
const row = (id, person_id, participation, supervisor_person_id) => ({
  id, revision: 1, person_id, participation, supervisor_person_id,
  fixed: false, overtime: false, team_lead: false, segments: [], ...at,
});
const shift = {
  id: 's1', assignment_type_id: 'ty', location_id: 'lo', service_ids: ['sv'], attributes: {},
  cancelled: false, locked: false, type_snapshot: {name: 'Synthetic clinic', definition: {}},
  ...at,
  participants: [
    row('a1', 'trainee', 'trainee', 'sup1'),
    row('a2', 'sup1', 'supervisor', null),
    row('a3', 'sup2', 'supervisor', null),
  ],
};
const w = {id: 'w1', revision: 4, status: 'draft', starts_on: '2026-10-01', ends_on: '2026-11-01',
  validation_current: true, validation: {valid: true, error_count: 0, findings: [], coverage: []}};
ctx.catalogues = {
  people: [
    {id: 'trainee', display_name: 'Synthetic Trainee'},
    {id: 'sup1', display_name: 'Dr Old Sup'},
    {id: 'sup2', display_name: 'Dr New Sup'},
  ],
  assignment_types: [{id: 'ty', name: 'Synthetic clinic', definition: {}}],
  locations: [{id: 'lo', name: 'Room 1'}],
  services: [{id: 'sv', name: 'Clinic A'}],
  memberships: [],
};
const data = {workspace: w, shifts: [shift]};
const scheduleHost = document.createElement('div');
scheduleHost.id = 'schedule-view';
main.append(scheduleHost);
const period = {unit: 'week', days: ['2026-10-04', '2026-10-05', '2026-10-06', '2026-10-07', '2026-10-08', '2026-10-09', '2026-10-10'], weekStart: 6};
scheduleView(ctx, scheduleHost, data, {schema_version: 1, mode: 'week', search: '', location_id: null, assignment_type_id: null, person_id: null},
  'week', 'week', 0, () => {}, {
    name: p => p?.display_name || '', code: p => p?.display_name?.slice(0, 2) || '',
    details() {}, open: undefined, view() {}, dnd: n => n, proposal: null, editable: true, fresh: true,
    selected: new Set(), onSelect() {}, refresh: async () => {},
  }, period, false);

const findChip = person => scheduleHost.querySelectorAll('.pchip').find(n => n.dataset.shift === 's1' && n.dataset.person === person);
const findBoxOf = person => findChip(person)?.closest('.team-box');
const origTraineeLabel = findChip('trainee').getAttribute('aria-label');
const origTraineeText = findChip('trainee').textContent;
const origSup1BoxLabel = findBoxOf('sup1').getAttribute('aria-label');

const commandArrived = deferred(), commandGate = deferred();
globalThis.fetch = async (path, opts = {}) => {
  const url = String(path);
  if (url.startsWith('/api/time/resolve?')) return json({instant: new URLSearchParams(url.split('?')[1]).get('local') + ':00Z'});
  if (url.startsWith('/api/people-picker?')) {
    return json({people: ctx.catalogues.people.map(({id, display_name}) => ({id, name: display_name, ambiguous: false})), sharing: false, has_more: false});
  }
  if (url.includes('/api/planner/preview')) {
    return new Response(JSON.stringify({error: {code: 'DATABASE_READ_TIMEOUT', message: 'Busy'}}), {status: 503, headers: {'content-type': 'application/json'}});
  }
  if (url.includes('/api/commands')) {
    commandArrived.resolve();
    await commandGate.promise;
    return new Response(JSON.stringify({error: {code: ERR_CODE, message: ERR_MSG}}), {status: ERR_STATUS, headers: {'content-type': 'application/json'}});
  }
  return json({});
};

shiftForm(ctx, data, shift);
const form = document.querySelectorAll('form').at(-1);
assert.ok(form && form.isConnected, 'session form opened');
const formDiag = () => `error=${JSON.stringify(form.querySelector('[aria-live="assertive"]')?.textContent || '')} supVal=${JSON.stringify(named(form, 'Named supervisor')?.value)}`;
await waitEvent(form, 'participants-changed', e => e.detail?.listSettled === true, 'people list settled', formDiag);
assert.equal(named(form, 'Named supervisor')?.value, 'sup1');
change(named(form, 'Named supervisor'), 'sup2');

form.dispatchEvent(new Event('submit'));
await withTimeout(commandArrived.promise, 'POST /api/commands', formDiag);
assert.ok(findBoxOf('trainee') === findBoxOf('sup2'), 'optimistic state shown while request is in flight');
assert.match(findChip('trainee').textContent, /Saving…/);

// Server refuses / errors -> exact rollback restores original DOM + editor stays open showing the error!
const errorBox = form.querySelector('[aria-live="assertive"]');
assert.ok(errorBox, 'form assertive error region present');
const errorShown = deferred();
const origReplace = errorBox.replaceChildren.bind(errorBox);
errorBox.replaceChildren = (...nodes) => {
  origReplace(...nodes);
  if (nodes.length && errorBox.textContent.trim().length > 0) errorShown.resolve(errorBox.textContent);
};
const saveFailed = waitEvent(window, 'rota-save-failed', () => true, 'rota-save-failed', formDiag);
commandGate.resolve();
const shownErrorText = await Promise.all([
  saveFailed,
  withTimeout(errorShown.promise, 'error notice rendered', formDiag),
]).then(([, text]) => text);

assert.equal(form.isConnected, true, 'editor stays open on error so user can review/fix');
assert.ok(findBoxOf('trainee') === findBoxOf('sup1'), 'trainee restored to original Dr Old Sup team box');
assert.equal(findChip('trainee').getAttribute('aria-label'), origTraineeLabel, 'exact original aria-label restored');
assert.equal(findChip('trainee').textContent, origTraineeText, 'exact original visible chip text restored');
assert.equal(findBoxOf('sup1').getAttribute('aria-label'), origSup1BoxLabel, 'exact original team-box aria-label restored');
assert.equal(findChip('trainee').classList.contains('is-saving'), false);
assert.doesNotMatch(scheduleHost.textContent, /Saving…/);
assert.ok(shownErrorText.length > 0, 'error notice displayed clearly');
assert.match(shownErrorText, new RegExp(ERR_MSG.slice(0, 12).replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'i'));
""")


def test_optimistic_assign_unassign_and_session_reset_rollback(client_modules):
    run_dom(client_modules, GRID_AND_FORM_PRELUDE + r"""
const {beginOptimisticShift} = await mod('optimistic_grid.js');
const {scheduleView} = await mod('planner_tools.js');

const at = {start: '2026-10-04T06:00:00Z', end: '2026-10-04T10:00:00Z'};
const shift = {
  id: 's1', assignment_type_id: 'ty', location_id: 'lo', service_ids: ['sv'], attributes: {},
  cancelled: false, locked: false, type_snapshot: {name: 'Synthetic clinic', definition: {}},
  ...at,
  participants: [{id: 'a1', revision: 1, person_id: 'p1', participation: 'staff', supervisor_person_id: null, fixed: false, overtime: false, team_lead: false, segments: [], ...at}],
};
const w = {id: 'w1', revision: 4, status: 'draft', starts_on: '2026-10-01', ends_on: '2026-11-01',
  validation_current: true, validation: {valid: true, error_count: 0, findings: [], coverage: []}};
ctx.catalogues = {
  people: [{id: 'p1', display_name: 'Alice Staff'}, {id: 'p2', display_name: 'Bob Newcomer'}],
  assignment_types: [{id: 'ty', name: 'Synthetic clinic', definition: {}}],
  locations: [{id: 'lo', name: 'Room 1'}],
  services: [{id: 'sv', name: 'Clinic A'}],
  memberships: [],
};
const scheduleHost = document.createElement('div');
scheduleHost.id = 'schedule-view';
main.append(scheduleHost);
const period = {unit: 'week', days: ['2026-10-04', '2026-10-05', '2026-10-06', '2026-10-07', '2026-10-08', '2026-10-09', '2026-10-10'], weekStart: 6};
scheduleView(ctx, scheduleHost, {workspace: w, shifts: [shift]},
  {schema_version: 1, mode: 'week', search: '', location_id: null, assignment_type_id: null, person_id: null},
  'week', 'week', 0, () => {}, {
    name: p => p?.display_name || '', code: p => p?.display_name?.slice(0, 2) || '',
    details() {}, open: undefined, view() {}, dnd: n => n, proposal: null, editable: true, fresh: true,
    selected: new Set(), onSelect() {}, refresh: async () => {},
  }, period, false);

// 1. Optimistic assign adds Bob Newcomer visibly + in aria-label with honest Saving… state.
const findChip = person => scheduleHost.querySelectorAll('.pchip').find(n => n.dataset.shift === 's1' && n.dataset.person === person);
const h1 = beginOptimisticShift('s1', {
  ...shift,
  participants: [...shift.participants, {id: 'pending-1', person_id: 'p2', participation: 'staff', supervisor_person_id: null, fixed: false, overtime: false, team_lead: false, segments: [], ...at}],
}, scheduleHost);
assert.ok(h1);
const bobChip = findChip('p2');
assert.ok(bobChip, 'Bob Newcomer chip painted immediately');
assert.match(bobChip.textContent, /Bob Newcomer/);
assert.match(bobChip.textContent, /Saving…/);
assert.match(bobChip.getAttribute('aria-label'), /Bob Newcomer.*saving$/i);

// 2. Rollback removes Bob Newcomer cleanly.
h1.rollback();
assert.equal(findChip('p2'), undefined);
assert.doesNotMatch(scheduleHost.textContent, /Saving…/);

// 3. Optimistic unassign removes Alice Staff visibly and shows honest Saving… state, then session reset rolls it back.
const h2 = beginOptimisticShift('s1', {...shift, participants: []}, scheduleHost);
assert.ok(h2);
assert.equal(findChip('p1'), undefined);
assert.match(scheduleHost.textContent, /Saving…/);
api.clearSessionState();
assert.ok(findChip('p1'), 'clearSessionState restores rolled-back chip');
assert.doesNotMatch(scheduleHost.textContent, /Saving…/);
""")


def test_supervisor_options_uses_map_lookup_and_per_form_abort_slots(client_modules):
    run_dom(client_modules, GRID_AND_FORM_PRELUDE + r"""
const {supervisorReads, supervisorChoice} = await mod('supervisor_options.js');
const {select} = await mod('dom.js');

// 1. Per-form AbortController slot isolation: two concurrent forms do NOT abort each other, while a new question on
// formA aborts formA's own stale request, and leavePage() aborts every active request.
const formA = document.createElement('form'), formB = document.createElement('form');
main.append(formA, formB);
ctx.me.identity_id = 'id1'; ctx.me.department = {id: 'dep1'}; ctx.me.roles = ['coordinator'];
ctx.permits = () => true;
const rota = {id: 'w1', revision: 3};
const readsA = supervisorReads(formA, ctx, rota, 'edit', () => true, () => false);
const readsB = supervisorReads(formB, ctx, rota, 'edit', () => true, () => false);

const reqs = [], reqWaiters = [];
const waitReq = n => reqs.length >= n ? Promise.resolve() : new Promise((resolve, reject) => {
  const t = globalThis.setTimeout(() => reject(new Error(`Timed out waiting for supervisor-options #${n}`)), 5000);
  reqWaiters.push({n, resolve, t});
});
const makeReply = (trainee, decisions) => json({
  workspace_id: 'w1', expected_revision: 3, trainee_person_id: trainee,
  supervision_configured: true, is_trainee: true,
  eligible_ids: decisions.filter(d => d.eligible).map(d => d.supervisor_person_id),
  decisions, can_manage_credentials: false,
});
globalThis.fetch = (url, opts = {}) => {
  const body = JSON.parse(opts.body);
  const rec = {trainee: body.trainee_person_id, aborted: false, gate: deferred()};
  opts.signal?.addEventListener('abort', () => { rec.aborted = true; });
  reqs.push(rec);
  for (let i = reqWaiters.length - 1; i >= 0; i--) {
    if (reqs.length >= reqWaiters[i].n) { const w = reqWaiters.splice(i, 1)[0]; globalThis.clearTimeout(w.t); w.resolve(); }
  }
  return rec.gate.promise.then(r => { if (rec.aborted) throw new DOMException('Aborted', 'AbortError'); return r; });
};

const pA1 = readsA.read({workspace_id: 'w1', expected_revision: 3, trainee_person_id: 't1'}).catch(e => e.code);
const pB1 = readsB.read({workspace_id: 'w1', expected_revision: 3, trainee_person_id: 't2'}).catch(e => e.code);
await waitReq(2);
assert.equal(reqs[0].aborted, false, 'formB supervisor read must not abort formA supervisor read');
assert.equal(reqs[1].aborted, false);

// New question on formA aborts formA's stale request immediately without affecting formB.
const pA2 = readsA.read({workspace_id: 'w1', expected_revision: 3, trainee_person_id: 't3'}).catch(e => e.code);
await waitReq(3);
assert.equal(reqs[0].aborted, true, 'newer question on formA must abort formA stale request');
assert.equal(reqs[1].aborted, false, 'formB request stays alive');
assert.equal(reqs[2].aborted, false);

// leavePage aborts both remaining active supervisor-options requests.
api.leavePage();
assert.equal(reqs[1].aborted, true);
assert.equal(reqs[2].aborted, true);
reqs.forEach(r => r.gate.resolve(new Response('{}')));
await Promise.all([pA1, pB1, pA2]);

// 2. O(1) peopleById Map lookup: 150 people x 50 decisions does NOT call people.find() linearly.
let findCalls = 0;
const people = Array.from({length: 150}, (_, i) => ({id: 'p' + i, display_name: 'Synthetic Person ' + i}));
const origFind = people.find.bind(people);
people.find = (...args) => { findCalls++; return origFind(...args); };
ctx.catalogues = {people, assignment_types: [], locations: [], services: []};

const formC = document.createElement('form');
main.append(formC);
const field = select('Named supervisor', [], '', false);
formC.append(field.wrap);
const readsC = supervisorReads(formC, ctx, rota, 'edit', () => true, () => false);
const decisions = Array.from({length: 50}, (_, i) => ({
  supervisor_person_id: 'p' + (i + 1),
  eligible: i % 2 === 0,
  intervals: [{start: '2026-10-04T06:00:00Z', end: '2026-10-04T10:00:00Z', eligible: i % 2 === 0, reasons: []}],
}));
globalThis.fetch = async () => makeReply('p0', decisions);
const readyEvent = deferred();
formC.addEventListener('supervisors-ready', () => readyEvent.resolve(), {once: true});
const choice = supervisorChoice(formC, ctx, field, readsC, () => true,
  async () => ({workspace_id: 'w1', expected_revision: 3, trainee_person_id: 'p0'}),
  () => {}, () => {}, id => 'Synthetic ' + id);
choice.refresh();
await readyEvent.promise;
assert.equal(findCalls, 0, 'supervisorChoice must index catalogues.people in a Map instead of calling .find()');
assert.equal(field.input.querySelectorAll('option').length, 26); // 25 eligible + 1 Not specified
""")
