"""Rendering-budget and behavioral-parity tests for Lane G (Split A: 60fps grid drawing, in-place patching & CSS).

Locks in work-done guarantees deterministically (zero per-cell container query roots, in-place collapse,
single-shift / delta patch parity across Week, People, and ScheduleGrid, roving tabindex, Month width classes,
and post-mount rule decoration) without wall-clock flakiness.
"""
import json
import re
import subprocess
from pathlib import Path

from tests.test_client_form_answers import FORM_DOM
from tests.test_client_week_group_head_tip import TIP_EXT

ROOT = Path(__file__).resolve().parents[1]
CSS_PATH = ROOT / 'apps/web/public/assets/app.css'


GRID_DOM_EXT = TIP_EXT + r"""
globalThis.CSS = { escape: s => String(s).replace(/([^a-zA-Z0-9_-])/g, '\\$1') };
Object.defineProperty(N.prototype, 'nextElementSibling', {
  get() {
    if (!this.parentElement) return null;
    const kids = this.parentElement.children;
    const i = kids.indexOf(this);
    return i >= 0 && i + 1 < kids.length ? kids[i + 1] : null;
  },
});
Object.defineProperty(N.prototype, 'previousElementSibling', {
  get() {
    if (!this.parentElement) return null;
    const kids = this.parentElement.children;
    const i = kids.indexOf(this);
    return i > 0 ? kids[i - 1] : null;
  },
});
Object.defineProperty(N.prototype, 'isConnected', {
  get() {
    let cur = this;
    while (cur) { if (cur === body) return true; cur = cur.parentElement; }
    return false;
  },
  configurable: true,
});
Object.defineProperty(N.prototype, 'tabIndex', {
  get() { const a = this.getAttribute('tabindex'); return a == null ? (this.tagName === 'BUTTON' ? 0 : -1) : Number(a); },
  set(v) { this.setAttribute('tabindex', String(v)); },
  configurable: true,
});
N.prototype.scrollTo = function() {};
N.prototype.scrollIntoView = function() {};
const extBaseMatches = N.prototype.matches;
N.prototype.matches = function(s) {
  if (s === ':disabled') return !!this.disabled;
  return s.split(',').some(part => {
    const p = part.trim();
    if (p === ':disabled') return !!this.disabled;
    if (p === '[data-rk]') return this.dataset?.rk != null || this.getAttribute('data-rk') != null;
    if (p === '[hidden]') return !!this.hidden || this.getAttribute('hidden') != null;
    if (p.includes(':not(')) {
      const m = p.match(/^(.*?):not\(([^)]+)\)(.*)$/);
      if (m) {
        const before = (m[1] + m[3]).trim();
        const negated = m[2];
        return (!before || this.matches(before)) && !this.matches(negated);
      }
    }
    return extBaseMatches.call(this, p);
  });
};
"""


def _run_node(client_modules: Path, body: str) -> dict:
    script = (
        FORM_DOM
        + GRID_DOM_EXT
        + body
        .replace('DOM_URL', json.dumps((client_modules / 'dom.js').as_uri()))
        .replace('PLANNER_WEEK', json.dumps((client_modules / 'planner_week.js').as_uri()))
        .replace('PLANNER_PEOPLE', json.dumps((client_modules / 'planner_people.js').as_uri()))
        .replace('PLANNER_RULES', json.dumps((client_modules / 'planner_rules.js').as_uri()))
        .replace('SCHEDULE_GRID', json.dumps((client_modules / 'schedule_grid.js').as_uri()))
        .replace('EDIT_DELTA', json.dumps((client_modules / 'edit_delta.js').as_uri()))
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stdout + out.stderr
    return json.loads(out.stdout)


def test_css_eliminates_per_cell_container_queries_and_universal_not():
    css = CSS_PATH.read_text(encoding='utf-8')
    no_comments = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
    # Zero per-cell container query roots on .pg-cell, .wk-cell, or .wk-head>.wk-day.
    assert '.pg-cell{container-type:' not in no_comments
    assert '.wk-cell{container:' not in no_comments
    assert '.wk-head>.wk-day{container-type:' not in no_comments
    # People row virtualisation spacer removed in Split A.
    assert '.pg-vspacer{' not in no_comments
    # Universal :not() selector on .people-grid replaced by explicit class list.
    assert '.people-grid :not(.pg-name,.pg-name *)' not in no_comments
    assert '.people-grid :is(.pg-day,.pg-cell,.pg-hours,.pg-tot,.pg-group-head,.pg-chip,.pg-more,.pg-open)' in no_comments
    # Grid-level column-width classes and table row content-visibility exist.
    for selector in (
        '.wk-grid.wk-pill-narrow',
        '.wk-grid.wk-pill-tight',
        '.wk-grid.wk-day-narrow',
        '.people-grid.pg-col-tight',
        '.people-grid.uniform.pg-col-wide',
        'content-visibility:auto;contain-intrinsic-size:auto 36px',
    ):
        assert selector in no_comments, f'Missing expected selector/rule in app.css: {selector}'


def test_people_timeline_full_rows_in_place_collapse_and_edit_parity(client_modules):
    got = _run_node(client_modules, r"""
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, innerHeight: 800, innerWidth: 1440, scrollY: 0, scrollX: 0,
  matchMedia: () => ({matches: false, addEventListener() {}}),
});
const pw = await import(PLANNER_WEEK);
const pp = await import(PLANNER_PEOPLE);
const ed = await import(EDIT_DELTA);

const categories = [{id: 'c0', name: 'Consultants', short_code: 'CON'}, {id: 'c1', name: 'Registrars', short_code: 'REG'}];
const people = [
  {id: 'p0', display_name: 'Dr. Synthetic Alpha', short_code: 'SA', active: true, tags: []},
  {id: 'p1', display_name: 'Dr. Synthetic Beta', short_code: 'SB', active: true, tags: []},
  {id: 'p2', display_name: 'Dr. Synthetic Gamma', short_code: 'SG', active: true, tags: []},
  {id: 'p3', display_name: 'Dr. Synthetic Delta', short_code: 'SD', active: true, tags: []},
];
const memberships = people.map((p, i) => ({id: `m${i}`, person_id: p.id, category_id: `c${i % 2}`, starts_on: '2026-01-01', ends_on: null}));
const days = ['2026-10-04', '2026-10-05', '2026-10-06'];
const mkShift = (id, day, participants, extra = {}) => ({
  id, workspace_id: 'w1', assignment_type_id: 't1', location_id: 'l1', service_ids: ['sv1'],
  start: `${day}T08:00:00Z`, end: `${day}T12:00:00Z`,
  locked: false, cancelled: false, closed: false, attributes: {},
  type_snapshot: {name: 'Clinic AM', short_code: 'AM', definition: {fields: [], requirements: [{minimum: 1}]}},
  participants,
  ...extra,
});
const mkPart = (id, pid, day, extra = {}) => ({
  id, person_id: pid, start: `${day}T08:00:00Z`, end: `${day}T12:00:00Z`, participation: 'staff', ...extra,
});
const mkCov = (id, assigned, cancelled = false) => ({
  shift_id: id, required: cancelled ? 0 : 1, available_eligible: assigned,
  places_open: cancelled ? 0 : Math.max(0, 1 - assigned), status: cancelled || assigned >= 1 ? 'covered' : 'gap',
});
const baseShifts = [
  mkShift('s0', '2026-10-04', [mkPart('a0', 'p0', '2026-10-04')]),
  mkShift('s1', '2026-10-05', []),
  mkShift('s2', '2026-10-06', [mkPart('a2', 'p2', '2026-10-06')]),
];
const mkData = (rev, shifts, findings = [], quotaRows = []) => ({
  workspace: {
    id: 'w1', revision: rev, status: 'draft', starts_on: days[0], ends_on: '2026-10-07',
    validation: {
      findings,
      coverage: shifts.map(s => mkCov(s.id, s.participants.length, s.cancelled)),
      quota_report: {rows: quotaRows},
    },
  },
  shifts, wishes: [],
});
const gridCtx = {
  me: {identity_id: 'id1', organisation: {timezone: 'UTC', week_start: 6, input_revision: 1, availability_revision: 1}, department: {}, person_id: null},
  permits: () => false,
  catalogues: {people, categories, memberships, locations: [{id: 'l1', name: 'Room 1'}], services: [{id: 'sv1', name: 'Clinic'}], assignment_types: [{id: 't1', name: 'Clinic AM', short_code: 'AM'}], rotation_types: []},
};
pp.peopleView.leave = false;
pp.peopleView.rotations = false;
pp.peopleView.group = 'rank';
pp.peopleView.sort = 'name';
pp.peopleView.find = '';
pp.peopleView.collapsed.clear();
pw.weekView.forPrint = false;

let openedShiftId = null;
const menuCalls = [];
const hooks = {
  name: p => p?.display_name || '', code: p => p?.short_code || '',
  details: s => { openedShiftId = s.id; },
  menu: t => { menuCalls.push({person_id: t.person_id, shift_id: t.shift?.id, locked: Boolean(t.shift?.locked), cancelled: Boolean(t.shift?.cancelled)}); return []; },
};
let curData = mkData(1, baseShifts);
const root = pp.peopleTimeline(gridCtx, curData, curData.shifts, hooks, false, days);
body.append(root);
const grid = root.querySelector('.people-grid');

// 1. Non-virtualised: all 4 person rows mounted; delegated click opens shift; in-place collapse preserves grid identity.
const allRowsMounted = grid.querySelectorAll('.pg-row.person-group').length === 4;
grid.querySelector('button.pg-chip').dispatchEvent(new Event('click', {bubbles: true}));
const toggle = grid.querySelector('.pg-group .wk-toggle');
toggle.dispatchEvent(new Event('click', {bubbles: true}));
const sameGridCollapse = root.querySelector('.people-grid') === grid;
const collapsedHidden = [...grid.querySelectorAll('.pg-row.person-group')].filter(r => r.hidden).length;
toggle.dispatchEvent(new Event('click', {bubbles: true}));
const expandedHidden = [...grid.querySelectorAll('.pg-row.person-group')].filter(r => r.hidden).length;

const snapshot = r => {
  const g = r.querySelector('.people-grid');
  return {
    rows: [...g.querySelectorAll('.pg-row.person-group')].map(row => ({
      pid: row.dataset.rowPerson,
      hours: row.querySelector('.pg-hours')?.textContent || '',
      hoursLabel: row.querySelector('.pg-hours')?.getAttribute('aria-label') || '',
      chips: [...row.querySelectorAll('button.pg-chip')].map(c => ({
        session: c.dataset.session,
        cls: c.className,
        text: c.textContent,
        aria: c.getAttribute('aria-label'),
      })),
    })),
    openRow: [...g.querySelectorAll('.pg-open-row .pg-cell')].map(c => c.getAttribute('aria-label') || ''),
    groups: [...g.querySelectorAll('.pg-group .wk-count')].map(c => c.textContent),
    legend: [...r.querySelectorAll('.legend-item')].map(n => n.textContent).sort(),
  };
};

// Focus a chip on p0 before patching to verify focus preservation.
const p0Chip = grid.querySelector('.pg-row[data-row-person="p0"] button.pg-chip');
p0Chip.focus = function() { document.activeElement = this; };
p0Chip.focus();

const steps = {};
const verifyStep = (label, nextData) => {
  const ids = ed.changedShiftIds(curData, nextData);
  const res = pp.patchPeopleShifts(root, nextData, ids, {visible: nextData.shifts});
  curData = nextData;
  const freshRoot = pp.peopleTimeline(gridCtx, nextData, nextData.shifts, hooks, false, days);
  const a = snapshot(root), b = snapshot(freshRoot);
  steps[label] = {
    ids,
    fallback: res.fallback,
    parity: JSON.stringify(a) === JSON.stringify(b),
    diff: JSON.stringify(a) === JSON.stringify(b) ? null : {patched: a, fresh: b},
  };
};

// assign p1 to s1
const sAssign = curData.shifts.map(s => s.id === 's1' ? mkShift('s1', '2026-10-05', [mkPart('a1', 'p1', '2026-10-05')]) : s);
verifyStep('assign', mkData(2, sAssign));

// overtime on p0's s0 (focus stays on p0's s0 chip!)
const sOT = sAssign.map(s => s.id === 's0' ? mkShift('s0', '2026-10-04', [mkPart('a0', 'p0', '2026-10-04', {overtime: true})]) : s);
verifyStep('overtime', mkData(3, sOT));
const focusKeptOnP0 = document.activeElement?.dataset?.person === 'p0' && document.activeElement?.dataset?.session === 's0';

// move p1 from s1 to s2 (alongside p2)
const sMove = sOT.map(s => s.id === 's1' ? mkShift('s1', '2026-10-05', []) : s.id === 's2' ? mkShift('s2', '2026-10-06', [mkPart('a2', 'p2', '2026-10-06'), mkPart('a1m', 'p1', '2026-10-06')]) : s);
verifyStep('move', mkData(4, sMove));

// swap p0 (s0) and p2 (s2)
const sSwap = sMove.map(s => s.id === 's0' ? mkShift('s0', '2026-10-04', [mkPart('a0s', 'p2', '2026-10-04')]) : s.id === 's2' ? mkShift('s2', '2026-10-06', [mkPart('a2s', 'p0', '2026-10-06'), mkPart('a1m', 'p1', '2026-10-06')]) : s);
verifyStep('swap', mkData(5, sSwap));

// lock s0
const sLock = sSwap.map(s => s.id === 's0' ? {...s, locked: true} : s);
verifyStep('lock', mkData(6, sLock));
const p2Row = [...grid.querySelectorAll('.pg-row')].find(r => r.dataset.rowPerson === 'p2');
const p2NameHead = p2Row?.querySelector('.pg-name');
p2NameHead?.dispatchEvent(new Event('contextmenu', {bubbles: true, cancelable: true}));
const peopleMenuSawPatchedRow = menuCalls.some(c => c.person_id === 'p2');

// close s0
const sClose = sLock.map(s => s.id === 's0' ? {...s, cancelled: true} : s);
verifyStep('close', mkData(7, sClose));

// remove p1 from s2
const sRemove = sClose.map(s => s.id === 's2' ? {...s, participants: s.participants.filter(p => p.person_id !== 'p1')} : s);
verifyStep('remove', mkData(8, sRemove));

// Undo back to sClose
verifyStep('undo', mkData(9, sClose));

// live update: validation finding + quota update arrives with no shift edit
verifyStep('live_update', mkData(9, sClose, [
  {code: 'MAX_HOURS', severity: 'error', person_id: 'p0', shift_id: 's2', message: 'Exceeds weekly limit'},
]));

// Fallback when sorted by hours and an edit changes relative row order
pp.peopleView.sort = 'hours-desc';
const sortRoot = pp.peopleTimeline(gridCtx, curData, curData.shifts, hooks, false, days);
body.append(sortRoot);
const sReorder = curData.shifts.map(s => s.id === 's1' ? mkShift('s1', '2026-10-05', [mkPart('a3', 'p3', '2026-10-05'), mkPart('a3b', 'p3', '2026-10-05')]) : s);
const sortFallback = pp.patchPeopleShifts(sortRoot, mkData(10, sReorder), ['s1'], {visible: sReorder});

console.log(JSON.stringify({
  allRowsMounted, openedShiftId, sameGridCollapse, collapsedHidden, expandedHidden,
  focusKeptOnP0, peopleMenuSawPatchedRow, steps, sortFallback,
}));
""")
    assert got['allRowsMounted'] is True
    assert got['openedShiftId'] == 's0'
    assert got['sameGridCollapse'] is True
    assert got['collapsedHidden'] == 2
    assert got['expandedHidden'] == 0
    assert got['focusKeptOnP0'] is True
    assert got['peopleMenuSawPatchedRow'] is True
    for name, res in got['steps'].items():
        assert res['fallback'] is False, (name, res)
        assert res['parity'] is True, (name, res['diff'])
    assert got['sortFallback']['fallback'] is True


def test_week_grid_in_place_collapse_and_full_edit_parity(client_modules):
    got = _run_node(client_modules, r"""
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, innerHeight: 900, innerWidth: 1440, scrollY: 0, scrollX: 0,
  matchMedia: () => ({matches: false, addEventListener() {}}),
});
const pw = await import(PLANNER_WEEK);
const ed = await import(EDIT_DELTA);

pw.weekView.groupBy = 'service';
pw.weekView.thenBy = 'none';
pw.weekView.onlyOpen = false;
pw.weekView.onlyIssues = false;
pw.collapsed.clear();

const services = [{id: 'sv0', name: 'Clinic 0'}, {id: 'sv1', name: 'Clinic 1'}];
const locations = [{id: 'l0', name: 'Room 0'}, {id: 'l1', name: 'Room 1'}];
const people = Array.from({length: 6}, (_, i) => ({id: `p${i}`, display_name: `Dr. Synthetic ${i}`, short_code: `S${i}`}));
const days = ['2026-10-04', '2026-10-05', '2026-10-06'];
const mkShift = (id, g, d, participants, extra = {}) => ({
  id, workspace_id: 'w1', assignment_type_id: 't0', location_id: `l${g}`, service_ids: [`sv${g}`],
  start: `${d}T08:00:00Z`, end: `${d}T12:00:00Z`,
  locked: false, cancelled: false, closed: false, attributes: {},
  type_snapshot: {name: 'Clinic AM', short_code: 'AM', definition: {fields: [], requirements: [{minimum: 1}]}},
  participants, ...extra,
});
const mkPart = (id, pid, d, extra = {}) => ({
  id, person_id: pid, start: `${d}T08:00:00Z`, end: `${d}T12:00:00Z`, participation: 'staff', ...extra,
});
const mkCov = s => ({
  shift_id: s.id, required: s.cancelled ? 0 : 1, available_eligible: s.participants.length,
  places_open: s.cancelled ? 0 : Math.max(0, 1 - s.participants.length),
  status: s.cancelled || s.participants.length >= 1 ? 'covered' : 'gap',
});
const baseShifts = [
  mkShift('s0', 0, '2026-10-04', []),
  mkShift('s1', 0, '2026-10-05', [mkPart('a1', 'p1', '2026-10-05')]),
  mkShift('s2', 1, '2026-10-04', [mkPart('a2', 'p2', '2026-10-04')]),
  mkShift('s3', 1, '2026-10-05', [mkPart('a3', 'p3', '2026-10-05')]),
];
const mkData = (rev, shifts, findings = []) => ({
  workspace: {id: 'w1', revision: rev, status: 'draft', starts_on: days[0], ends_on: '2026-10-07', validation: {findings, coverage: shifts.map(mkCov)}},
  shifts, wishes: [],
});
const gridCtx = {
  me: {organisation: {timezone: 'UTC', week_start: 6}, person_id: null},
  catalogues: {people, locations, services, assignment_types: [], memberships: [], categories: []},
};
const period = {days, page: 0, has_previous: false, has_next: false, unit: 'week'};
let latestData = mkData(1, baseShifts);
const weekMenuCalls = [];
const hooksFor = (d, fresh = true) => ({
  name: p => p?.display_name || '', code: p => p?.short_code || '', details: () => {}, dnd: n => n, proposal: null,
  editable: true, fresh, selected: new Set(), onSelect: () => {}, refresh: async () => {}, tallies: true,
  live: () => latestData,
  menu: t => { weekMenuCalls.push({shift_id: t.shift?.id, person_id: t.person_id, locked: Boolean(t.shift?.locked), cancelled: Boolean(t.shift?.cancelled), shifts: (t.shifts || []).map(x => ({id: x.id, cancelled: Boolean(x.cancelled)}))}); return []; },
});

const root = pw.weekGrid(gridCtx, latestData, latestData.shifts, period, () => {}, hooksFor(latestData));
body.append(root);
const grid = root.querySelector('.wk-grid');

// 1. In-place group collapse preserves exact .wk-grid and child row DOM nodes.
const toggles = [...grid.querySelectorAll('.wk-group .wk-toggle')];
const rowNodesBefore = [...grid.querySelectorAll('.wk-row:not(.wk-head):not(.wk-group)')];
toggles[0].dispatchEvent(new Event('click', {bubbles: true}));
const sameGridOnCollapse = root.querySelector('.wk-grid') === grid;
const hiddenRowsCount = rowNodesBefore.filter(r => r.hidden).length;
toggles[0].dispatchEvent(new Event('click', {bubbles: true}));
const hiddenRowsAfterExpand = rowNodesBefore.filter(r => r.hidden).length;
const allSameRowNodes = [...grid.querySelectorAll('.wk-row:not(.wk-head):not(.wk-group)')].every((r, i) => r === rowNodesBefore[i]);

const cellFor = (g, id) => [...g.querySelectorAll('.wk-cell')].find(c => c.dataset.session === id);
const snapshot = r => {
  const g = r.querySelector('.wk-grid');
  return {
    cells: ['s0', 's1', 's2', 's3'].map(id => {
      const c = cellFor(g, id);
      return {
        id,
        text: c.textContent,
        aria: [...c.querySelectorAll('button')].map(b => b.getAttribute('aria-label') || b.textContent),
        covState: [...c.querySelectorAll('.wk-coverage-state')].map(n => ({cls: n.className, text: n.textContent, aria: n.getAttribute('aria-label')})),
      };
    }),
    days: [...g.querySelectorAll('.wk-day')].map(d => d.querySelector('.wk-cov')?.textContent || ''),
    groups: [...g.querySelectorAll('.wk-group')].map(gr => [...gr.querySelectorAll('.wk-cell')].map(c => c.textContent)),
    legend: [...r.querySelectorAll('.legend-item')].map(n => n.textContent).sort(),
  };
};

// Focus p1 chip in s1 before patching overtime to verify focus preservation.
const s1Chip = cellFor(grid, 's1').querySelector('button.pchip[data-assignment="a1"]');
s1Chip.focus = function() { document.activeElement = this; };
s1Chip.focus();

const s0CellBefore = cellFor(grid, 's0');
const s3CellBefore = cellFor(grid, 's3');
const steps = {};
let curData = latestData;
const verifyStep = (label, nextData, fresh = true) => {
  const ids = ed.changedShiftIds(curData, nextData);
  latestData = nextData;
  const res = pw.patchWeekShifts(root, nextData, ids, {fresh, checking: !fresh});
  curData = nextData;
  const freshRoot = pw.weekGrid(gridCtx, nextData, nextData.shifts, period, () => {}, hooksFor(nextData, fresh));
  const a = snapshot(root), b = snapshot(freshRoot);
  steps[label] = {
    ids,
    fallback: res.fallback,
    parity: JSON.stringify(a) === JSON.stringify(b),
    diff: JSON.stringify(a) === JSON.stringify(b) ? null : {patched: a, fresh: b},
  };
};

// assign p0 to s0
const sAssign = curData.shifts.map(s => s.id === 's0' ? mkShift('s0', 0, '2026-10-04', [mkPart('a0', 'p0', '2026-10-04')]) : s);
verifyStep('assign', mkData(2, sAssign));

// overtime on p1 in s1 (keeps focus on a1!)
const sOT = sAssign.map(s => s.id === 's1' ? mkShift('s1', 0, '2026-10-05', [mkPart('a1', 'p1', '2026-10-05', {overtime: true})]) : s);
verifyStep('overtime', mkData(3, sOT));
const focusKeptOnA1 = document.activeElement?.dataset?.assignment === 'a1';

// move p0 from s0 to s2
const sMove = sOT.map(s => s.id === 's0' ? mkShift('s0', 0, '2026-10-04', []) : s.id === 's2' ? mkShift('s2', 1, '2026-10-04', [mkPart('a2', 'p2', '2026-10-04'), mkPart('a0m', 'p0', '2026-10-04')]) : s);
verifyStep('move', mkData(4, sMove));

// swap p1 (s1) and p3 (s3)
const sSwap = sMove.map(s => s.id === 's1' ? mkShift('s1', 0, '2026-10-05', [mkPart('a1s', 'p3', '2026-10-05')]) : s.id === 's3' ? mkShift('s3', 1, '2026-10-05', [mkPart('a3s', 'p1', '2026-10-05')]) : s);
verifyStep('swap', mkData(5, sSwap));

// lock s2
const sLock = sSwap.map(s => s.id === 's2' ? {...s, locked: true} : s);
verifyStep('lock', mkData(6, sLock));
const s2ChipLocked = cellFor(grid, 's2').querySelector('button.pchip[data-person="p2"]');
s2ChipLocked?.dispatchEvent(new Event('contextmenu', {bubbles: true, cancelable: true}));
const weekMenuSawLocked = weekMenuCalls.some(c => c.shift_id === 's2' && c.person_id === 'p2' && c.locked === true);

// close s0
const sClose = sLock.map(s => s.id === 's0' ? {...s, cancelled: true} : s);
verifyStep('close', mkData(7, sClose));
const s0RowHead = cellFor(grid, 's0').parentElement.querySelector('.wk-rowhead');
s0RowHead?.dispatchEvent(new Event('contextmenu', {bubbles: true, cancelable: true}));
const weekMenuSawClosed = weekMenuCalls.some(c => c.shift_id === 's0' && c.cancelled === true && c.shifts.length === 1 && c.shifts[0].id === 's1');

// remove p0 from s2
const sRemove = sClose.map(s => s.id === 's2' ? {...s, participants: s.participants.filter(p => p.person_id !== 'p0')} : s);
verifyStep('remove', mkData(8, sRemove));

// Undo back to sClose
verifyStep('undo', mkData(9, sClose));

// live update: save starts async check (fresh=false), then check settles (fresh=true) with error finding on untouched s3
verifyStep('live_checking', mkData(9, sClose), false);
verifyStep('live_settled', mkData(9, sClose, [{code: 'REST', severity: 'error', shift_id: 's3', person_id: 'p1', message: 'Rest breach'}]), true);

// Structural change (moving shift to another day) returns null / fallback: true.
const movedData = mkData(10, sClose.map(s => s.id === 's0' ? {...s, start: '2026-10-05T08:00:00Z', end: '2026-10-05T12:00:00Z'} : s));
const movedChanged = ed.changedShiftIds(curData, movedData);
const movedPatch = pw.patchWeekShifts(root, movedData, ['s0']);

console.log(JSON.stringify({
  sameGridOnCollapse, hiddenRowsCount, hiddenRowsAfterExpand, allSameRowNodes,
  sameTargetCellElement: cellFor(grid, 's0') === s0CellBefore,
  sameUntouchedCellElement: cellFor(grid, 's3') === s3CellBefore,
  focusKeptOnA1, weekMenuSawLocked, weekMenuSawClosed, steps, movedChanged, movedPatch,
}));
""")
    assert got['sameGridOnCollapse'] is True
    assert got['hiddenRowsCount'] == 1
    assert got['hiddenRowsAfterExpand'] == 0
    assert got['allSameRowNodes'] is True
    assert got['sameTargetCellElement'] is True
    assert got['sameUntouchedCellElement'] is True
    assert got['focusKeptOnA1'] is True
    assert got['weekMenuSawLocked'] is True
    assert got['weekMenuSawClosed'] is True
    for name, res in got['steps'].items():
        assert res['fallback'] is False, (name, res)
        assert res['parity'] is True, (name, res['diff'])
    assert got['movedChanged'] is None
    assert got['movedPatch']['fallback'] is True


def test_schedule_grid_in_place_collapse_and_single_shift_patch(client_modules):
    got = _run_node(client_modules, r"""
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, innerHeight: 900, innerWidth: 1440, scrollY: 0, scrollX: 0,
  matchMedia: () => ({matches: false, addEventListener() {}}),
});
const pw = await import(PLANNER_WEEK);
const sg = await import(SCHEDULE_GRID);

pw.collapsed.clear();
pw.weekView.onlyOpen = false;
pw.weekView.onlyIssues = false;

const people = [
  {id: 'p1', display_name: 'Dr. Synthetic Alpha', short_code: 'DA'},
  {id: 'p2', display_name: 'Dr. Synthetic Beta', short_code: 'DB'},
];
const days = ['2026-10-04', '2026-10-05'];
const shifts = [
  {
    id: 's1', workspace_id: 'w1', assignment_type_id: 't1', location_id: 'l1', service_ids: ['sv1'],
    start: '2026-10-04T08:00:00Z', end: '2026-10-04T12:00:00Z',
    locked: false, cancelled: false, closed: false, attributes: {},
    type_snapshot: {name: 'Clinic', short_code: 'CL', definition: {fields: [], requirements: [{minimum: 1}]}},
    participants: [{id: 'a1', person_id: 'p1', start: '2026-10-04T08:00:00Z', end: '2026-10-04T12:00:00Z', participation: 'staff'}],
  },
  {
    id: 's2', workspace_id: 'w1', assignment_type_id: 't1', location_id: 'l1', service_ids: ['sv1'],
    start: '2026-10-05T08:00:00Z', end: '2026-10-05T12:00:00Z',
    locked: false, cancelled: false, closed: false, attributes: {},
    type_snapshot: {name: 'Clinic', short_code: 'CL', definition: {fields: [], requirements: [{minimum: 1}]}},
    participants: [{id: 'a2', person_id: 'p2', start: '2026-10-05T08:00:00Z', end: '2026-10-05T12:00:00Z', participation: 'staff'}],
  },
];
const gridCtx = {
  me: {organisation: {timezone: 'UTC', week_start: 6}, person_id: null},
  permits: () => false,
  catalogues: {people, locations: [{id: 'l1', name: 'Room 1'}], services: [{id: 'sv1', name: 'Service A'}], assignment_types: [{id: 't1', name: 'Clinic', short_code: 'CL'}], memberships: [], categories: []},
};
const data = {
  workspace: {id: 'w1', revision: 1, status: 'draft', starts_on: days[0], ends_on: '2026-10-06', validation: {findings: [], coverage: [{shift_id: 's1', required: 1, available_eligible: 1, places_open: 0, status: 'covered'}, {shift_id: 's2', required: 1, available_eligible: 1, places_open: 0, status: 'covered'}]}},
  shifts, wishes: [],
};
const root = sg.scheduleGrid(gridCtx, data, data.shifts, days, {rows: 'person', columns: 'day', group: 'service', subgroup: 'none', cells: 'counts'}, 6, {
  name: p => p?.display_name || '', code: p => p?.short_code || '', details: () => {}, dnd: n => n, proposal: null,
  editable: true, fresh: true, selected: new Set(), onSelect: () => {}, refresh: async () => {}, tallies: true,
});
body.append(root);
const grid = root.querySelector('.sg-grid');

// 1. In-place collapse keeps exact same .sg-grid node identity.
const toggle = grid.querySelector('.pg-group .wk-toggle');
const dataRows = [...grid.querySelectorAll('.pg-row[data-row-person]')];
toggle.dispatchEvent(new Event('click', {bubbles: true}));
const sameGrid = root.querySelector('.sg-grid') === grid;
const hiddenCount = dataRows.filter(r => r.hidden).length;
toggle.dispatchEvent(new Event('click', {bubbles: true}));
const shownAgain = dataRows.filter(r => !r.hidden).length;

// 2. In-place single-shift patch reassigns s1 from p1 to p2 (both rows already exist).
const nextData = {
  ...data,
  workspace: {...data.workspace, revision: 2},
  shifts: data.shifts.map(s => s.id === 's1' ? {
    ...s,
    participants: [{id: 'a3', person_id: 'p2', start: s.start, end: s.end, participation: 'staff'}],
  } : s),
};
const patchRes = sg.patchScheduleGridShifts(root, nextData, ['s1']);
const personRow = id => [...grid.querySelectorAll('.pg-row')].find(r => r.dataset.rowPerson === id);
const p1Hours = personRow('p1').querySelector('.pg-hours').textContent;
const p2Hours = personRow('p2').querySelector('.pg-hours').textContent;

console.log(JSON.stringify({sameGrid, hiddenCount, shownAgain, patchRes: {patched: patchRes.patched, fallback: patchRes.fallback}, p1Hours, p2Hours}));
""")
    assert got['sameGrid'] is True
    assert got['hiddenCount'] == 2
    assert got['shownAgain'] == 2
    assert got['patchRes']['fallback'] is False and got['patchRes']['patched'] >= 2
    assert got['p1Hours'] == '0 h'
    assert got['p2Hours'] == '8 h'


def test_roving_structural_navigation_and_explicit_tabindex_zero(client_modules):
    """Blocker 6 regression: roving() must write explicit tabindex="0" attribute even on native <button>s
    whose .tabIndex property defaults to 0, and structural arrow navigation skips hidden collapsed rows."""
    got = _run_node(client_modules, r"""
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, innerHeight: 900, innerWidth: 1440, scrollY: 0, scrollX: 0,
  matchMedia: () => ({matches: false, addEventListener() {}}),
});
const dom = await import(DOM_URL);
const pw = await import(PLANNER_WEEK);

const scroller = dom.el('div', {class: 'wk-scroller'});
const grid = dom.el('div', {class: 'wk-grid', role: 'grid'});
const makeRow = (id, hidden = false) => {
  const r = dom.el('div', {class: 'wk-row', role: 'row'});
  r.hidden = hidden;
  for (let c = 0; c < 3; c++) {
    const b = dom.el('button', {type: 'button', 'data-id': `${id}_${c}`}, `${id}_${c}`);
    // Emulate browser native <button>: .tabIndex defaults to 0 before any tabindex attribute is written.
    Object.defineProperty(b, 'tabIndex', {
      get() { const a = this.getAttribute('tabindex'); return a == null ? 0 : Number(a); },
      set(v) { this.setAttribute('tabindex', String(v)); },
      configurable: true,
    });
    b.focus = function() { document.activeElement = this; this.dispatchEvent(new FocusEvent('focusin', {bubbles: true})); };
    r.append(dom.el('div', {class: 'wk-cell', role: 'gridcell'}, b));
  }
  return r;
};
const r0 = makeRow('r0', false);
const r1 = makeRow('r1', true);   // collapsed / hidden group row
const r2 = makeRow('r2', false);
grid.append(r0, r1, r2);
scroller.append(grid);
body.append(scroller);
pw.roving(grid, scroller);

await new Promise(r => setTimeout(r, 20));
const zeroAttrCount = [...grid.querySelectorAll('button')].filter(b => b.getAttribute('tabindex') === '0').length;
const minusOneCount = [...grid.querySelectorAll('button')].filter(b => b.getAttribute('tabindex') === '-1').length;

const b00 = r0.querySelector('[data-id="r0_0"]');
b00.focus();
const press = (key, opts = {}) => {
  document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key, bubbles: true, cancelable: true, ...opts}));
  return document.activeElement.dataset.id;
};
const right = press('ArrowRight');
const down = press('ArrowDown');   // skips hidden r1 -> lands on r2_1
const up = press('ArrowUp');       // skips hidden r1 -> returns to r0_1
const endRow = press('End');       // r0_2
const homeRow = press('Home');     // r0_0
const ctrlEnd = press('End', {ctrlKey: true});     // r2_2
const ctrlHome = press('Home', {ctrlKey: true});   // r0_0

console.log(JSON.stringify({zeroAttrCount, minusOneCount, right, down, up, endRow, homeRow, ctrlEnd, ctrlHome}));
""")
    assert got == {
        'zeroAttrCount': 1,
        'minusOneCount': 8,
        'right': 'r0_1',
        'down': 'r2_1',
        'up': 'r0_1',
        'endRow': 'r0_2',
        'homeRow': 'r0_0',
        'ctrlEnd': 'r2_2',
        'ctrlHome': 'r0_0',
    }, got


def test_month_view_sets_pill_width_classes_at_narrow_column_width(client_modules):
    """Blocker 5 regression: Month mode must measure its .wk-day header AFTER monthBands() builds it
    so .wk-pill-narrow / .wk-pill-tight are applied at 1010px viewports."""
    got = _run_node(client_modules, r"""
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, innerHeight: 900, innerWidth: 1010, scrollY: 0, scrollX: 0,
  matchMedia: () => ({matches: false, addEventListener() {}}),
});
// Install ResizeObserver BEFORE importing planner_week/loading so observeSize binds to our mock.
const roInstances = [];
globalThis.ResizeObserver = class {
  constructor(cb) { this.cb = cb; this.els = new Set(); roInstances.push(this); }
  observe(el) { this.els.add(el); }
  unobserve(el) { this.els.delete(el); }
  disconnect() { this.els.clear(); }
};
const pw = await import(PLANNER_WEEK);

pw.weekView.groupBy = 'service';
pw.weekView.thenBy = 'none';
pw.weekView.onlyOpen = false;
pw.weekView.onlyIssues = false;
pw.collapsed.clear();

const days = Array.from({length: 31}, (_, i) => `2026-10-${String(i + 1).padStart(2, '0')}`);
const gridCtx = {
  me: {organisation: {timezone: 'UTC', week_start: 6}, person_id: null},
  catalogues: {
    people: [{id: 'p1', display_name: 'Dr. Synthetic Verylongname', short_code: 'SV'}],
    locations: [{id: 'l1', name: 'Room 1'}],
    services: [{id: 'sv1', name: 'Clinic 1'}],
    assignment_types: [], memberships: [], categories: [],
  },
};
const shift = {
  id: 's1', workspace_id: 'w1', assignment_type_id: 't1', location_id: 'l1', service_ids: ['sv1'],
  start: '2026-10-04T08:00:00Z', end: '2026-10-04T12:00:00Z',
  locked: false, cancelled: false, closed: false, attributes: {},
  type_snapshot: {name: 'Clinic AM', short_code: 'AM', definition: {fields: [], requirements: [{minimum: 1}]}},
  participants: [{id: 'a1', person_id: 'p1', start: '2026-10-04T08:00:00Z', end: '2026-10-04T12:00:00Z', participation: 'staff'}],
};
const data = {
  workspace: {id: 'w1', revision: 1, status: 'draft', starts_on: days[0], ends_on: '2026-11-01', validation: {findings: [], coverage: [{shift_id: 's1', required: 1, available_eligible: 1, places_open: 0, status: 'covered'}]}},
  shifts: [shift], wishes: [],
};
const period = {days, page: 0, has_previous: false, has_next: false, unit: 'month', label: '2026-10-01'};

const root = pw.weekGrid(gridCtx, data, data.shifts, period, () => {}, {
  name: p => p?.display_name || '', code: p => p?.short_code || '', details: () => {}, dnd: n => n, proposal: null,
  editable: true, fresh: true, selected: new Set(), onSelect: () => {}, refresh: async () => {}, tallies: true,
});
body.append(root);
const grid = root.querySelector('.wk-grid');
const dayCol = grid.querySelector('.wk-head > .wk-day');
globalThis.getComputedStyle = () => ({paddingLeft: '5px', paddingRight: '5px'});
const fireRo = async w => {
  dayCol.offsetWidth = w; dayCol.clientWidth = w;
  for (const ro of roInstances) if (ro.els.has(dayCol)) ro.cb([{target: dayCol, contentRect: {width: w, height: 32}}]);
  await new Promise(r => setTimeout(r, 20));
};
await fireRo(110);
const narrowAt110 = grid.classList.contains('wk-pill-narrow');
const tightAt110 = grid.classList.contains('wk-pill-tight');

await fireRo(80);
const tightAt80 = grid.classList.contains('wk-pill-tight');

console.log(JSON.stringify({hasDayCol: !!dayCol, narrowAt110, tightAt110, tightAt80}));
""")
    assert got == {
        'hasDayCol': True,
        'narrowAt110': True,
        'tightAt110': False,
        'tightAt80': True,
    }, got


def test_planner_rules_decorates_names_and_days_after_offscreen_mount(client_modules):
    """Blocker 1 regression: attachRules built off-screen must run a full decorate() once main mounts
    so every [data-rk-pin] name and day heading receives keyboard tabindex on first load."""
    got = _run_node(client_modules, r"""
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, innerHeight: 900, innerWidth: 1440, scrollY: 0, scrollX: 0,
  matchMedia: () => ({matches: false, addEventListener() {}}),
});
const dom = await import(DOM_URL);
const pr = await import(PLANNER_RULES);

const page = dom.el('div', {});
dom.buildingPage(page);
const bodyWrap = dom.el('div', {class: 'planner-body'});
const mainCol = dom.el('div', {class: 'planner-main'});
bodyWrap.append(mainCol);
page.append(bodyWrap);

const data = {
  workspace: {id: 'w1', revision: 1, status: 'draft', starts_on: '2026-10-04', ends_on: '2026-10-11', validation: {findings: [], coverage: []}},
  shifts: [], wishes: [],
};
const ruleCtx = {
  me: {organisation: {timezone: 'UTC', week_start: 6}, person_id: null},
  catalogues: {people: [], locations: [], services: [], assignment_types: [], memberships: [], categories: []},
};
pr.mountRules(ruleCtx, data, bodyWrap, mainCol, {
  editable: true, canPropose: false, canRequestException: false,
  policy: () => undefined, sentence: () => '', rotaChanges: () => {}, refresh: async () => {},
  openRule: () => {}, changeForEveryone: () => {}, cover: () => undefined,
  personDetails: () => dom.el('div', {}), ownRules: () => [],
});

// Add names and day headings while still detached (the exact page-build order in app.ts).
const dayHead = pr.tag(dom.el('div', {class: 'pg-day'}, 'Sun 4'), {kind: 'day', label: 'Sun 4 Oct', day: '2026-10-04', days: ['2026-10-04'], shifts: []}, {pin: true});
const personHead = pr.tag(dom.el('div', {class: 'pg-name'}, 'Dr. Synthetic A'), {kind: 'person', person: 'p1', label: 'Dr. Synthetic A', days: ['2026-10-04'], shifts: []}, {pin: true});
mainCol.append(dayHead, personHead);

// Flush rAF while still off-screen (old code dropped decoration permanently here).
await new Promise(r => setTimeout(r, 20));
const beforeMountTabs = [dayHead.getAttribute('tabindex'), personHead.getAttribute('tabindex')];

// Mount the built page and signal buildingPage(null) as drawPage() does.
body.append(page);
dom.buildingPage(null);
await new Promise(r => setTimeout(r, 20));
const afterMountTabs = [dayHead.getAttribute('tabindex'), personHead.getAttribute('tabindex')];

console.log(JSON.stringify({beforeMountTabs, afterMountTabs}));
""")
    assert got['afterMountTabs'] == ['0', '0'], got


def test_place_near_repositions_when_anchor_moves_without_scroll_or_resize(client_modules):
    got = _run_node(client_modules, r"""
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, innerHeight: 900, innerWidth: 1440, scrollY: 0, scrollX: 0,
  matchMedia: () => ({matches: false, addEventListener() {}}),
});
globalThis.cancelAnimationFrame = clearTimeout;
const dom = await import(DOM_URL);

let rect = {left: 100, top: 80, right: 180, bottom: 110, width: 80, height: 30};
const anchor = dom.el('button', {type: 'button'}, 'Menu');
anchor.getBoundingClientRect = () => rect;
const panel = dom.el('div', {class: 'popover', role: 'menu'});
panel.offsetWidth = 160;
panel.offsetHeight = 120;
body.append(anchor, panel);

const placer = dom.placeNear(panel, anchor, {placement: 'below'});
const initialTop = panel.style.getPropertyValue('top');
const initialLeft = panel.style.getPropertyValue('left');

// Simulate a banner appearing above and a side panel narrowing/shifting the trigger (no scroll, no window resize).
rect = {left: 240, top: 150, right: 320, bottom: 180, width: 80, height: 30};
for (let i = 0; i < 3; i++) await new Promise(r => setTimeout(r, 5));
const movedTop = panel.style.getPropertyValue('top');
const movedLeft = panel.style.getPropertyValue('left');

placer.dispose();
console.log(JSON.stringify({initialTop, initialLeft, movedTop, movedLeft}));
process.exit(0);
""")
    assert got == {
        'initialTop': '116px',
        'initialLeft': '100px',
        'movedTop': '186px',
        'movedLeft': '240px',
    }, got
