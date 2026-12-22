"""Lane I PR 2 deterministic tests (Refs #1227):
- Instant optimistic Save-to-grid (forms.ts + draft_impact.ts + optimistic_grid.ts + planner_week.ts):
  visible text/team-box grouping AND accessible aria-label update immediately on Save with honest
  Saving... / ', saving' indicators (zero inline styles), Submit/save-state remain honest, 200 OK
  clears saving markers and keeps confirmed state, and 503/409/422 errors roll back byte-for-byte.
- supervisor_options.ts O(1) peopleById Map lookup + per-form latestSignal abort isolation.

All async coordination uses deterministic promise arrival gates (no fixed settle/setTimeout waits)."""
import json

import pytest

from tests.test_client_draft_edit_lifecycle import app_fn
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


def test_save_open_next_and_quick_saves_while_check_finishes_keep_submit_and_grid_honest(client_modules):
    """#3996 + Lane I PR 2: save -> open next session at once -> several quick saves in a row while checks finish,
    plus network-failure rollback. Uses deterministic promise arrival gates only (zero fixed settle/setTimeout waits)."""
    app_source = (client_modules / 'app.js').read_text(encoding='utf-8')
    check_helpers = app_fn(app_source, 'staleHealth') + app_fn(app_source, 'sayCheckEnded')
    run_dom(client_modules, GRID_AND_FORM_PRELUDE + r"""
const {shiftForm} = await mod('forms.js');
const {scheduleView} = await mod('planner_tools.js');
const {applyCommittedShiftRows, checkOfShown} = await mod('edit_delta.js');
const {el, icon, notYet, releaseHold, focusQuietly} = await mod('dom.js');
const {elapsed} = await mod('loading.js');
const {
  checkingWords, waitingWord, CHECK_NOT_STARTED, CHECK_RESULTS_LOADING, CHECK_NEWER,
  CHECK_NEWER_WAIT, CHECK_CANCELLED, CHECK_RESULTS_WAIT, CHECK_RESULTS_FOCUS, CHECK_INCOMPLETE, CHECK_WAIT,
} = await mod('rule_check_api.js');

// Support descendant selectors (e.g. '.app-footer [data-check-line]') and Node.contains in COLLECTION_DOM.
const baseQsa = N.prototype.querySelectorAll;
N.prototype.querySelectorAll = function(sel) {
  const parts = String(sel).split(',').map(p => p.trim()).filter(Boolean);
  if (parts.every(p => !/\s/.test(p))) return baseQsa.call(this, sel);
  const out = [];
  for (const part of parts) {
    const tokens = part.split(/\s+/);
    let nodes = [this];
    for (const tok of tokens) nodes = nodes.flatMap(n => baseQsa.call(n, tok));
    for (const n of nodes) if (!out.includes(n)) out.push(n);
  }
  return out;
};
if (!N.prototype.contains) N.prototype.contains = function(other) {
  for (let cur = other; cur; cur = cur.parentNode) if (cur === this) return true;
  return false;
};

// Wire the real #3996 check-status helpers from compiled app.js against a real footer + Submit button.
let nowOffset = 0;
Date.now = () => Date.parse('2026-10-08T10:00:00Z') + nowOffset;
let autoCheckKey = 'w1:4:done';
const checkUnstarted = '', checkSync = false;
const ownSavingNow = () => api.ownSavingNow();
const checkSuperseded = () => false;
const checkStopFor = () => null;
""" + check_helpers + r"""

const at1 = {start: '2026-10-04T06:00:00Z', end: '2026-10-04T10:00:00Z'};
const at2 = {start: '2026-10-05T06:00:00Z', end: '2026-10-05T10:00:00Z'};
const makeRow = (id, person_id, participation, supervisor_person_id, at) => ({
  id, revision: 1, person_id, participation, supervisor_person_id,
  fixed: false, overtime: false, team_lead: false, segments: [], ...at,
});
const makeShift = (id, at) => ({
  id, assignment_type_id: 'ty', location_id: 'lo', service_ids: ['sv'], attributes: {},
  cancelled: false, locked: false, type_snapshot: {name: 'Synthetic clinic', definition: {}},
  ...at,
  participants: [
    makeRow(id + '-a1', 'trainee', 'trainee', 'sup1', at),
    makeRow(id + '-a2', 'sup1', 'supervisor', null, at),
    makeRow(id + '-a3', 'sup2', 'supervisor', null, at),
  ],
});
const s1 = makeShift('s1', at1), s2 = makeShift('s2', at2);
let heldDraft = {
  workspace: {
    id: 'w1', revision: 4, content_revision: 4, status: 'draft',
    starts_on: '2026-10-01', ends_on: '2026-11-01',
    validation_current: true, validation: {valid: true, error_count: 0, fingerprint: 'fp4', findings: [], coverage: []},
  },
  shifts: [s1, s2],
  current_fingerprint: 'fp4', current_input_revision: 3, current_availability_revision: 1,
};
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

const scheduleHost = document.createElement('div');
scheduleHost.id = 'schedule-view';
const footer = el('div', {class: 'app-footer'});
const pills = el('div', {class: 'health-pills fix-pills'});
footer.append(pills);
const submit = el('button', {'data-tip': 'Check it first'}, 'Submit for review…');
submit.dataset.stepTip = 'Check it first';
const decisions = el('div', {class: 'rota-decisions'}, submit);
main.append(scheduleHost, footer, decisions);

const startCheckingFor = rev => {
  autoCheckKey = `w1:${rev}:pending`;
  const line = elapsed('Checking the rota', Date.now() - 2000);
  line.dataset.checkLine = 'Checking the rota';
  line.setAttribute('data-check-line', 'Checking the rota');
  line.dataset.checkOwner = autoCheckKey;
  line.setAttribute('data-check-owner', autoCheckKey);
  const old = el('button', {class: 'health-pill err', 'aria-busy': 'true', 'aria-label': '1 must fix'}, '1 must fix');
  old.dataset.footerAct = 'fix-pill:err';
  old.setAttribute('data-footer-act', 'fix-pill:err');
  pills.replaceChildren(old, line);
  notYet(submit, 'Waits for the rota check', true);
  submit.dataset.checkHold = '1';
  submit.setAttribute('data-check-hold', '1');
};
const completeJob = (rev, inputRev = 3) => ({
  id: 'job-' + rev, status: 'succeeded',
  delta: {
    kind: 'complete_check', workspace_id: 'w1', revision: rev, stale: false, partial: false,
    current_input_revision: inputRev, current_availability_revision: 1,
    current_fingerprint: 'fp' + rev, health: {summary: {}},
    validation: {fingerprint: 'fp' + rev, findings: [], coverage: []},
  },
});

const period = {unit: 'week', days: ['2026-10-04', '2026-10-05', '2026-10-06', '2026-10-07', '2026-10-08', '2026-10-09', '2026-10-10'], weekStart: 6};
scheduleView(ctx, scheduleHost, heldDraft, {schema_version: 1, mode: 'week', search: '', location_id: null, assignment_type_id: null, person_id: null},
  'week', 'week', 0, () => {}, {
    name: p => p?.display_name || '', code: p => p?.display_name?.slice(0, 2) || '',
    details() {}, open: undefined, view() {}, dnd: n => n, proposal: null, editable: true, fresh: true,
    selected: new Set(), onSelect() {}, refresh: async () => {},
  }, period, false);

const findChip = (sid, person) => scheduleHost.querySelectorAll('.pchip').find(n => n.dataset.shift === sid && n.dataset.person === person);
const findBoxOf = (sid, person) => findChip(sid, person)?.closest('.team-box');

let pendingCmd = null;
let refreshWaiter = null;
ctx.refresh = () => { refreshWaiter?.resolve(); refreshWaiter = null; return Promise.resolve(); };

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
    const active = pendingCmd;
    assert.ok(active, 'unexpected command without active test gate');
    active.arrived.resolve(parsed);
    return await active.gate.promise;
  }
  return json({});
};

const openFormFor = async sid => {
  const shiftObj = heldDraft.shifts.find(x => x.id === sid);
  shiftForm(ctx, heldDraft, shiftObj);
  const form = document.querySelectorAll('form').at(-1);
  assert.ok(form && form.isConnected, `form opened for ${sid}`);
  const diag = () => `sid=${sid} error=${JSON.stringify(form.querySelector('[aria-live="assertive"]')?.textContent || '')}`;
  await waitEvent(form, 'participants-changed', e => e.detail?.listSettled === true, `people list settled for ${sid}`, diag);
  return {form, diag};
};

// 1. Save #1 on s1 (rev 4 -> 5): optimistic paint + honest saving; check ending while saving CANNOT open Submit!
const {form: form1, diag: diag1} = await openFormFor('s1');
change(named(form1, 'Named supervisor'), 'sup2');
const cmd1 = {arrived: deferred(), gate: deferred()};
pendingCmd = cmd1;
refreshWaiter = deferred();
startCheckingFor(5);
form1.dispatchEvent(new Event('submit'));
const body1 = await withTimeout(cmd1.arrived.promise, 'command #1', diag1);

assert.ok(findBoxOf('s1', 'trainee') === findBoxOf('s1', 'sup2'), 's1 visibly moved to Dr New Sup while saving');
assert.match(findChip('s1', 'trainee').textContent, /Saving…/);
assert.match(findChip('s1', 'trainee').getAttribute('aria-label'), /with Dr New Sup.*saving$/i);
assert.equal(api.ownSavingNow(), true);
// While Save #1 is in flight, sayCheckEnded MUST NOT release Submit.
assert.equal(sayCheckEnded(autoCheckKey, {id: 'w1', revision: 5}, completeJob(5), 'current'), false);
assert.equal(submit.getAttribute('aria-disabled'), 'true', 'Submit stays held while a save is in flight');

const reply1 = {
  workspace: {...heldDraft.workspace, revision: 5, content_revision: 5, validation_current: false, validation: {scope: 'command_changes', checking: true}},
  shifts: [{...s1, participants: body1.payload.participants.map((p, i) => ({...p, id: 's1-r5-' + i}))}],
  removed_shift_ids: [], shift_id: 's1',
};
const saved1 = waitEvent(form1, 'rota-form-saved', () => true, 'form1 saved', diag1);
cmd1.gate.resolve(json(reply1));
await Promise.all([saved1, withTimeout(refreshWaiter.promise, 'refresh #1', diag1)]);
heldDraft = applyCommittedShiftRows(heldDraft, reply1);
assert.equal(heldDraft.workspace.revision, 5);
assert.equal(form1.isConnected, false, 'form1 closed immediately on 200 OK');
assert.doesNotMatch(findChip('s1', 'trainee').textContent, /Saving…/);
assert.doesNotMatch(findChip('s1', 'trainee').getAttribute('aria-label'), /saving/i);
assert.equal(submit.getAttribute('aria-disabled'), 'true', 'Submit stays held after 200 OK until rev-5 check finishes');

// 2. Open the NEXT session (s2) at once while rev-5 check is still running; rev-5 check finishes under open editor!
const {form: form2, diag: diag2} = await openFormFor('s2');
const job5 = completeJob(5);
assert.equal(checkOfShown(heldDraft, job5), 'current', 'rev-5 check matches heldDraft rev 5');
assert.equal(sayCheckEnded(autoCheckKey, heldDraft.workspace, job5, 'current'), true, 'check ending under open next editor stops clock');
assert.equal(footer.querySelector('[data-check-line]'), null, 'checking clock removed once rev-5 check ends');
assert.match(footer.textContent, /Check finished · awaiting results/);
assert.equal(submit.getAttribute('aria-disabled'), null, 'Submit opens once authoritative rev-5 check completes');
assert.equal(form2.isConnected, true, 'open next-session editor stays untouched when check finishes');

// 3. Several quick saves in a row on s2: Save #2 (rev 5 -> 6), then Save #3 (rev 6 -> 7) while rev-6 check finishes!
change(named(form2, 'Named supervisor'), 'sup2');
const cmd2 = {arrived: deferred(), gate: deferred()};
pendingCmd = cmd2;
refreshWaiter = deferred();
startCheckingFor(6);
form2.dispatchEvent(new Event('submit'));
const body2 = await withTimeout(cmd2.arrived.promise, 'command #2', diag2);
assert.ok(findBoxOf('s2', 'trainee') === findBoxOf('s2', 'sup2'), 's2 visibly moved to Dr New Sup while saving');
assert.match(findChip('s2', 'trainee').textContent, /Saving…/);
assert.match(findChip('s2', 'trainee').getAttribute('aria-label'), /with Dr New Sup.*saving$/i);

const reply2 = {
  workspace: {...heldDraft.workspace, revision: 6, content_revision: 6, validation_current: false, validation: {scope: 'command_changes', checking: true}},
  shifts: [{...s2, participants: body2.payload.participants.map((p, i) => ({...p, id: 's2-r6-' + i}))}],
  removed_shift_ids: [], shift_id: 's2',
};
const saved2 = waitEvent(form2, 'rota-form-saved', () => true, 'form2 saved', diag2);
cmd2.gate.resolve(json(reply2));
await Promise.all([saved2, withTimeout(refreshWaiter.promise, 'refresh #2', diag2)]);
heldDraft = applyCommittedShiftRows(heldDraft, reply2);
assert.equal(heldDraft.workspace.revision, 6);
assert.equal(submit.getAttribute('aria-disabled'), 'true', 'Submit held for rev 6');

// Immediately open s2 again for Save #3 (rev 6 -> 7) before rev-6 check has landed!
const {form: form3, diag: diag3} = await openFormFor('s2');
change(named(form3, 'Named supervisor'), 'sup1');
const cmd3 = {arrived: deferred(), gate: deferred()};
pendingCmd = cmd3;
refreshWaiter = deferred();
startCheckingFor(7);
form3.dispatchEvent(new Event('submit'));
const body3 = await withTimeout(cmd3.arrived.promise, 'command #3', diag3);
assert.ok(findBoxOf('s2', 'trainee') === findBoxOf('s2', 'sup1'), 's2 visibly moved back to Dr Old Sup while saving');
assert.match(findChip('s2', 'trainee').textContent, /Saving…/);

const reply3 = {
  workspace: {...heldDraft.workspace, revision: 7, content_revision: 7, validation_current: false, validation: {scope: 'command_changes', checking: true}},
  shifts: [{...s2, participants: body3.payload.participants.map((p, i) => ({...p, id: 's2-r7-' + i}))}],
  removed_shift_ids: [], shift_id: 's2',
};
const saved3 = waitEvent(form3, 'rota-form-saved', () => true, 'form3 saved', diag3);
cmd3.gate.resolve(json(reply3));
await Promise.all([saved3, withTimeout(refreshWaiter.promise, 'refresh #3', diag3)]);
heldDraft = applyCommittedShiftRows(heldDraft, reply3);
assert.equal(heldDraft.workspace.revision, 7);

// Now the LATE check for rev 6 arrives while the screen holds rev 7: MUST NEVER open Submit!
const job6 = completeJob(6);
assert.equal(checkOfShown(heldDraft, job6), 'unproven', 'rev-6 check must NEVER match rev-7 draft on screen');
sayCheckEnded(autoCheckKey, heldDraft.workspace, job6, checkOfShown(heldDraft, job6));
assert.equal(submit.getAttribute('aria-disabled'), 'true', 'Submit MUST stay held when stale rev-6 check arrives for rev 7');

// Now the authoritative check for rev 7 arrives: Submit opens cleanly!
startCheckingFor(7);
const job7 = completeJob(7);
assert.equal(checkOfShown(heldDraft, job7), 'current', 'rev-7 check matches heldDraft rev 7');
assert.equal(sayCheckEnded(autoCheckKey, heldDraft.workspace, job7, 'current'), true);
assert.equal(submit.getAttribute('aria-disabled'), null, 'Submit opens once authoritative rev-7 check confirms');

// 4. Network failure (unconfirmed outcome past confirmation window) rolls back byte-for-byte and shows error!
const origS1Label = findChip('s1', 'trainee').getAttribute('aria-label');
const origS1Text = findChip('s1', 'trainee').textContent;
assert.ok(findBoxOf('s1', 'trainee') === findBoxOf('s1', 'sup2'));
const {form: form4, diag: diag4} = await openFormFor('s1');
change(named(form4, 'Named supervisor'), 'sup1');
const errorBox4 = form4.querySelector('[aria-live="assertive"]');
const errorShown4 = deferred();
const origReplace4 = errorBox4.replaceChildren.bind(errorBox4);
errorBox4.replaceChildren = (...nodes) => {
  origReplace4(...nodes);
  if (nodes.length && errorBox4.textContent.trim().length > 0) errorShown4.resolve(errorBox4.textContent);
};
const cmd4 = {arrived: deferred(), gate: deferred()};
pendingCmd = cmd4;
form4.dispatchEvent(new Event('submit'));
await withTimeout(cmd4.arrived.promise, 'command #4', diag4);
assert.ok(findBoxOf('s1', 'trainee') === findBoxOf('s1', 'sup1'), 's1 optimistically shows Dr Old Sup while saving');
assert.match(findChip('s1', 'trainee').textContent, /Saving…/);

// Simulate network failure + confirmation window expiry -> UnconfirmedSave -> exact rollback!
const saveFailed4 = waitEvent(window, 'rota-save-failed', () => true, 'rota-save-failed #4', diag4);
window.addEventListener('rota-save-checking', () => { nowOffset += 200_000; }, {once: true});
cmd4.gate.reject(new TypeError('Failed to fetch'));
const errText4 = await Promise.all([
  saveFailed4,
  withTimeout(errorShown4.promise, 'network failure notice rendered', diag4),
]).then(([, text]) => text);

assert.equal(form4.isConnected, true, 'editor stays open on network/unconfirmed failure');
assert.ok(findBoxOf('s1', 'trainee') === findBoxOf('s1', 'sup2'), 's1 rolled back to Dr New Sup team box');
assert.equal(findChip('s1', 'trainee').getAttribute('aria-label'), origS1Label, 's1 exact aria-label restored');
assert.equal(findChip('s1', 'trainee').textContent, origS1Text, 's1 exact visible text restored');
assert.doesNotMatch(scheduleHost.textContent, /Saving…/);
assert.match(errText4, /confirm|try again/i);
""")
