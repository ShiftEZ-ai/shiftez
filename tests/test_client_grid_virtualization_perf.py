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
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=120)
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
pw.weekView.sortBy = 'time';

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
  {
    id: 's3', workspace_id: 'w1', assignment_type_id: 't1', location_id: 'l1', service_ids: ['sv1'],
    start: '2026-10-05T13:00:00Z', end: '2026-10-05T17:00:00Z',
    locked: false, cancelled: false, closed: false, attributes: {},
    type_snapshot: {name: 'Clinic', short_code: 'CL', definition: {fields: [], requirements: [{minimum: 1}]}},
    participants: [{id: 'a3', person_id: 'p1', start: '2026-10-05T13:00:00Z', end: '2026-10-05T17:00:00Z', participation: 'staff'}],
  },
];
const gridCtx = {
  me: {organisation: {timezone: 'UTC', week_start: 6}, person_id: null},
  permits: () => false,
  catalogues: {people, locations: [{id: 'l1', name: 'Room 1'}], services: [{id: 'sv1', name: 'Service A'}], assignment_types: [{id: 't1', name: 'Clinic', short_code: 'CL'}], memberships: [], categories: []},
};
const data = {
  workspace: {id: 'w1', revision: 1, status: 'draft', starts_on: days[0], ends_on: '2026-10-06', validation: {findings: [], coverage: [
    {shift_id: 's1', required: 1, available_eligible: 1, places_open: 0, status: 'covered'},
    {shift_id: 's2', required: 1, available_eligible: 1, places_open: 0, status: 'covered'},
    {shift_id: 's3', required: 1, available_eligible: 1, places_open: 0, status: 'covered'},
  ]}},
  shifts, wishes: [],
};
const hooks = {
  name: p => p?.display_name || '', code: p => p?.short_code || '', details: () => {}, dnd: n => n, proposal: null,
  editable: true, fresh: true, selected: new Set(), onSelect: () => {}, refresh: async () => {}, tallies: true,
};
const root = sg.scheduleGrid(gridCtx, data, data.shifts, days, {rows: 'person', columns: 'day', group: 'service', subgroup: 'none', cells: 'counts'}, 6, hooks);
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

// 2. In-place single-shift patch reassigns s1 from p1 to p2 while p1 still keeps s3 (no empty row).
const nextData = {
  ...data,
  workspace: {...data.workspace, revision: 2},
  shifts: data.shifts.map(s => s.id === 's1' ? {
    ...s,
    participants: [{id: 'a1b', person_id: 'p2', start: s.start, end: s.end, participation: 'staff'}],
  } : s),
};
const patchRes = sg.patchScheduleGridShifts(root, nextData, ['s1']);
const personRow = id => [...grid.querySelectorAll('.pg-row')].find(r => r.dataset.rowPerson === id);
const p1Hours = personRow('p1').querySelector('.pg-hours').textContent;
const p2Hours = personRow('p2').querySelector('.pg-hours').textContent;

// 3. Removing p1's LAST shift MUST fall back to redraw (never leave an empty "0 h" row).
const emptyData = {
  ...nextData,
  workspace: {...nextData.workspace, revision: 3},
  shifts: nextData.shifts.map(s => s.id === 's3' ? {...s, participants: []} : s),
};
const emptyFallback = sg.patchScheduleGridShifts(root, emptyData, ['s3']);

// 4. With Sort: Hours, an edit that reverses row order MUST fall back to redraw.
pw.weekView.sortBy = 'hours';
const hoursRoot = sg.scheduleGrid(gridCtx, data, data.shifts, days, {rows: 'person', columns: 'day', group: 'service', subgroup: 'none', cells: 'codes'}, 6, hooks);
body.append(hoursRoot);
const hoursReorderFallback = sg.patchScheduleGridShifts(hoursRoot, nextData, ['s1']);

console.log(JSON.stringify({
  sameGrid, hiddenCount, shownAgain,
  patchRes: {patched: patchRes.patched, fallback: patchRes.fallback},
  p1Hours, p2Hours,
  emptyFallback: emptyFallback.fallback,
  hoursReorderFallback: hoursReorderFallback.fallback,
}));
""")
    assert got['sameGrid'] is True
    assert got['hiddenCount'] == 2
    assert got['shownAgain'] == 2
    assert got['patchRes']['fallback'] is False and got['patchRes']['patched'] >= 2
    assert got['p1Hours'] == '4 h'
    assert got['p2Hours'] == '8 h'
    assert got['emptyFallback'] is True
    assert got['hoursReorderFallback'] is True


def test_roving_structural_navigation_and_explicit_tabindex_zero(client_modules):
    """Blocker 6 & P1-2 regression: roving() must write explicit tabindex="0" attribute even on native <button>s
    whose .tabIndex property defaults to 0, skip hidden collapsed rows, and cross sparse Month rows on ArrowRight."""
    got = _run_node(client_modules, r"""
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, innerHeight: 900, innerWidth: 1440, scrollY: 0, scrollX: 0,
  matchMedia: () => ({matches: false, addEventListener() {}}),
});
const dom = await import(DOM_URL);
const pw = await import(PLANNER_WEEK);

const scroller = dom.el('div', {class: 'wk-scroller'});
const grid = dom.el('div', {class: 'wk-grid', role: 'grid'});
const setRect = (el, x, y, w, h) => {
  const r = {left: x, top: y, right: x + w, bottom: y + h, width: w, height: h};
  el.getBoundingClientRect = () => r;
  el.getClientRects = () => el.closest('[hidden]') ? [] : [r];
};
const makeRow = (id, y, hidden = false, cols = [0, 1, 2]) => {
  const r = dom.el('div', {class: 'wk-row', role: 'row'});
  r.hidden = hidden;
  for (let c = 0; c < 3; c++) {
    const cell = dom.el('div', {class: 'wk-cell', role: 'gridcell'});
    setRect(cell, c * 100, y, 90, 40);
    if (cols.includes(c)) {
      const b = dom.el('button', {type: 'button', 'data-id': `${id}_${c}`}, `${id}_${c}`);
      Object.defineProperty(b, 'tabIndex', {
        get() { const a = this.getAttribute('tabindex'); return a == null ? 0 : Number(a); },
        set(v) { this.setAttribute('tabindex', String(v)); },
        configurable: true,
      });
      setRect(b, c * 100 + 5, y + 5, 80, 30);
      b.focus = function() { document.activeElement = this; this.dispatchEvent(new FocusEvent('focusin', {bubbles: true})); };
      cell.append(b);
    }
    r.append(cell);
  }
  return r;
};
const r0 = makeRow('r0', 0, false);
const r1 = makeRow('r1', 50, true);   // collapsed / hidden group row
const r2 = makeRow('r2', 50, false);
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

// Sparse Month grid: r0 only has col 0, r1 only has col 2 -> ArrowRight from r0_0 MUST cross to r1_2.
const mGrid = dom.el('div', {class: 'wk-grid mo-grid', role: 'grid'});
const mScroller = dom.el('div', {class: 'wk-scroller'}, mGrid);
const mr0 = makeRow('m0', 0, false, [0]);
const mr1 = makeRow('m1', 50, false, [2]);
mGrid.append(mr0, mr1);
body.append(mScroller);
pw.roving(mGrid, mScroller);
await new Promise(r => setTimeout(r, 20));
mr0.querySelector('[data-id="m0_0"]').focus();
const monthArrowRight = press('ArrowRight');

console.log(JSON.stringify({zeroAttrCount, minusOneCount, right, down, up, endRow, homeRow, ctrlEnd, ctrlHome, monthArrowRight}));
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
        'monthArrowRight': 'm1_2',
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


def test_lift_footer_status_replace_drops_old_strip_without_restoring(client_modules):
    """P0-1 regression: lifting a replacement footer status on an in-place patch must never re-insert
    the previous status strip back into #main .planner-main above the real footer."""
    got = _run_node(client_modules, r"""
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, innerHeight: 900, innerWidth: 1440, scrollY: 0, scrollX: 0,
  matchMedia: () => ({matches: false, addEventListener() {}}),
});
const dom = await import(DOM_URL);
const footer = dom.el('footer', {class: 'app-footer'}, dom.el('div', {class: 'page-status'}));
const mainPage = dom.el('div', {id: 'main'});
const plannerMain = dom.el('div', {class: 'planner-main'});
const oldStrip = dom.footerStatus(dom.el('span', {}, 'Ready · score 53.7'));
plannerMain.append(oldStrip);
mainPage.append(plannerMain);
body.append(mainPage, footer);

// Initial full draw lifts oldStrip into .app-footer .page-status and leaves a comment anchor in plannerMain.
dom.liftFooterStatus(mainPage, false);
const footerBefore = footer.querySelector('.page-status').textContent;
const inMainBefore = mainPage.querySelectorAll('.footer-status').length;

// In-place patch builds a detached content fragment carrying the new "Waiting to check" footer status.
const patchContent = dom.el('div', {});
patchContent.append(dom.footerStatus(dom.el('span', {}, 'Waiting to check')));
dom.liftFooterStatus(patchContent, true);
const footerAfter = footer.querySelector('.page-status').textContent;
const inMainAfter = mainPage.querySelectorAll('.footer-status').length;

console.log(JSON.stringify({footerBefore, inMainBefore, footerAfter, inMainAfter}));
process.exit(0);
""")
    assert got == {
        'footerBefore': 'Ready · score 53.7',
        'inMainBefore': 0,
        'footerAfter': 'Waiting to check',
        'inMainAfter': 0,
    }, got


def test_update_rules_data_rereads_rule_map_and_keeps_exception_marks(client_modules):
    """P0-3 regression: updateRulesData must re-read the rule map when already loaded and preserve
    approved-exception marks on edited cells; first hover after an edit must also read live dataNow."""
    got = _run_node(client_modules, r"""
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, innerHeight: 900, innerWidth: 1440, scrollY: 0, scrollX: 0,
  matchMedia: () => ({matches: false, addEventListener() {}}),
});
let ruleMapCalls = 0;
globalThis.fetch = async (url) => {
  if (String(url).includes('/rule-map')) {
    ruleMapCalls++;
    const payload = {
      days: ['2026-10-04'],
      shifts: ['s1'],
      checked: true, fresh: true,
      rules: [{
        id: 'r1', name: 'Max consecutive', kind: 'consecutive', severity: 'error', safety: true,
        exception_allowed: true, adjustable: false, number: null, department_value: null, adjusted: null,
        off: false, workspace_only: false, overrides: [], overridden_by: [],
        named: {people: ['p1'], services: [], locations: [], types: [], weekdays: null, dated: false},
        sessions: [0], people: {p1: [[0, 0]]}, replaced: {}, days: [0], lines: [],
        status: {state: 'met', errors: 0, warnings: 0},
      }],
      markers: [{
        kind: 'exception', rule_id: 'r1', rule_name: 'Max consecutive', text: 'Approved exception',
        by: 'u1', by_name: 'Approver', at: '2026-10-01T00:00:00Z',
        people: ['p1'], services: [], locations: [], types: [], days: [0], sessions: [0], global: false,
      }],
    };
    return {
      ok: true, status: 200,
      headers: {get: (k) => String(k).toLowerCase() === 'content-type' ? 'application/json' : null},
      text: async () => JSON.stringify(payload),
      json: async () => payload,
    };
  }
  return {ok: true, status: 200, headers: {get: () => 'application/json'}, json: async () => ({})};
};
const dom = await import(DOM_URL);
const pr = await import(PLANNER_RULES);

const makeData = (rev) => ({
  workspace: {id: 'w1', revision: rev, status: 'draft', starts_on: '2026-10-04', ends_on: '2026-10-11', validation: {evaluated_at: `t${rev}`, findings: [], coverage: []}},
  current_fingerprint: `fp${rev}`,
  shifts: [], wishes: [],
});
const ruleCtx = {
  me: {organisation: {timezone: 'UTC', week_start: 6}, person_id: null},
  catalogues: {people: [], locations: [], services: [], assignment_types: [], memberships: [], categories: []},
};
const hooks = {
  editable: true, canPropose: false, canRequestException: false,
  policy: () => undefined, sentence: () => '', rotaChanges: () => {}, refresh: async () => {},
  openRule: () => {}, changeForEveryone: () => {}, cover: () => undefined,
  personDetails: () => dom.el('div', {}), ownRules: () => [],
};

// Case A: first hover comes AFTER an edit patch -> load() must fetch live dataNow (rev 2) and paint marks.
const wrapA = dom.el('div', {class: 'planner-body'});
const mainA = dom.el('div', {class: 'planner-main'});
wrapA.append(mainA);
body.append(wrapA);
const chipA = pr.tag(dom.el('button', {type: 'button', class: 'pchip', 'aria-label': 'Dr. Alpha'}, 'Alpha'), {kind: 'assignment', person: 'p1', shift: 's1', day: '2026-10-04', label: 'Dr. Alpha'}, {own: true});
mainA.append(chipA);
pr.mountRules(ruleCtx, makeData(1), wrapA, mainA, hooks);
await new Promise(r => setTimeout(r, 20));
pr.updateRulesData(makeData(2), [chipA]);
const evFocus = new Event('focusin', {bubbles: false});
Object.defineProperty(evFocus, 'currentTarget', {value: mainA});
mainA.dispatchEvent(evFocus);
await new Promise(r => setTimeout(r, 30));
const afterLateHoverMarks = mainA.querySelectorAll('.rk-mark').length;
const afterLateHoverLabel = chipA.getAttribute('aria-label');

// Case B: rule map already loaded -> edit replaces chip -> updateRulesData re-reads rule map & decorates mark.
const chipB = pr.tag(dom.el('button', {type: 'button', class: 'pchip', 'aria-label': 'Dr. Alpha'}, 'Alpha'), {kind: 'assignment', person: 'p1', shift: 's1', day: '2026-10-04', label: 'Dr. Alpha'}, {own: true});
chipA.replaceWith(chipB);
pr.updateRulesData(makeData(3), [chipB]);
await new Promise(r => setTimeout(r, 30));
const afterPatchMarks = mainA.querySelectorAll('.rk-mark').length;
const afterPatchLabel = chipB.getAttribute('aria-label');

console.log(JSON.stringify({ruleMapCalls, afterLateHoverMarks, afterLateHoverLabel, afterPatchMarks, afterPatchLabel}));
process.exit(0);
""")
    assert got['ruleMapCalls'] == 2, got
    assert got['afterLateHoverMarks'] == 1, got
    assert 'Approved exception' in got['afterLateHoverLabel'], got
    assert got['afterPatchMarks'] == 1, got
    assert 'Approved exception' in got['afterPatchLabel'], got


def test_week_patch_preserves_day_zero_column_resize_grip(client_modules):
    """P1-3 regression: editing a shift on day 0 must update the day 0 header in place so its .dt-resize
    column grip and header DOM node survive every edit."""
    got = _run_node(client_modules, r"""
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, innerHeight: 900, innerWidth: 1440, scrollY: 0, scrollX: 0,
  matchMedia: () => ({matches: false, addEventListener() {}}),
});
const pw = await import(PLANNER_WEEK);
pw.weekView.groupBy = 'service';
pw.weekView.thenBy = 'none';
pw.weekView.onWidth = () => {};
pw.weekView.widths = {};
pw.collapsed.clear();

const days = ['2026-10-04', '2026-10-05'];
const gridCtx = {
  me: {organisation: {timezone: 'UTC', week_start: 6}, person_id: null},
  catalogues: {
    people: [{id: 'p1', display_name: 'Dr. Synthetic Alpha', short_code: 'SA'}],
    locations: [{id: 'l1', name: 'Room 1'}],
    services: [{id: 'sv1', name: 'Clinic 1'}],
    assignment_types: [{id: 't1', name: 'Clinic AM', short_code: 'AM'}],
    memberships: [], categories: [],
  },
};
const s0 = {
  id: 's0', workspace_id: 'w1', assignment_type_id: 't1', location_id: 'l1', service_ids: ['sv1'],
  start: '2026-10-04T08:00:00Z', end: '2026-10-04T12:00:00Z',
  locked: false, cancelled: false, closed: false, attributes: {},
  type_snapshot: {name: 'Clinic AM', short_code: 'AM', definition: {fields: [], requirements: [{minimum: 1}]}},
  participants: [],
};
const data0 = {
  workspace: {id: 'w1', revision: 1, status: 'draft', starts_on: days[0], ends_on: '2026-10-06', validation: {findings: [], coverage: [{shift_id: 's0', required: 1, available_eligible: 0, places_open: 1, status: 'gap'}]}},
  shifts: [s0], wishes: [],
};
const period = {days, page: 0, has_previous: false, has_next: false, unit: 'week', label: days[0]};
const root = pw.weekGrid(gridCtx, data0, data0.shifts, period, () => {}, {
  name: p => p?.display_name || '', code: p => p?.short_code || '', details: () => {}, dnd: n => n, proposal: null,
  editable: true, fresh: true, selected: new Set(), onSelect: () => {}, refresh: async () => {}, tallies: true,
});
body.append(root);
const head0Before = root.querySelector('.wk-head > .wk-day');
const grip0Before = head0Before?.querySelector(':scope > .dt-resize');
const gripsBefore = root.querySelectorAll('.dt-resize').length;

const data1 = {
  ...data0,
  workspace: {...data0.workspace, revision: 2, validation: {findings: [], coverage: [{shift_id: 's0', required: 1, available_eligible: 1, places_open: 0, status: 'covered'}]}},
  shifts: [{...s0, participants: [{id: 'a1', person_id: 'p1', start: s0.start, end: s0.end, participation: 'staff'}]}],
};
const patchRes = pw.patchWeekShifts(root, data1, ['s0'], {fresh: true, checking: false, rota: data1.shifts, unfiltered: data1.shifts});
const head0After = root.querySelector('.wk-head > .wk-day');
const grip0After = head0After?.querySelector(':scope > .dt-resize');
const gripsAfter = root.querySelectorAll('.dt-resize').length;

console.log(JSON.stringify({
  fallback: patchRes.fallback,
  sameHeadNode: head0Before === head0After,
  sameGripNode: !!grip0Before && grip0Before === grip0After,
  gripsBefore, gripsAfter,
  covTextAfter: head0After?.querySelector('.wk-cov')?.textContent,
}));
process.exit(0);
""")
    assert got == {
        'fallback': False,
        'sameHeadNode': True,
        'sameGripNode': True,
        'gripsBefore': 2,
        'gripsAfter': 2,
        'covTextAfter': '1/1',
    }, got


def test_golden_rule_whole_page_parity_25_settings_and_40_edit_chain(client_modules):
    """Golden-rule whole-page parity proof: across all 25 Week/People/Timeline/Counts settings AND a continuous
    40-edit chain (assign, remove, last-duty remove, replace, overtime, team_lead, lock, close, undo), every
    in-place patch matches a fresh draw of the exact same data across the whole rendered view (grid rows, order,
    headings, column handles .dt-resize, .view-legend entries, draggable wiring, and accessible names)."""
    got = _run_node(client_modules, r"""
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, innerHeight: 900, innerWidth: 1440, scrollY: 0, scrollX: 0,
  matchMedia: () => ({matches: false, addEventListener() {}}),
});
const pw = await import(PLANNER_WEEK);
const pp = await import(PLANNER_PEOPLE);
const sg = await import(SCHEDULE_GRID);
const ed = await import(EDIT_DELTA);
const dom = await import(DOM_URL);

const days = ['2026-10-04', '2026-10-05', '2026-10-06', '2026-10-07'];
const categories = [{id: 'c0', name: 'Consultants', short_code: 'CON'}, {id: 'c1', name: 'Registrars', short_code: 'REG'}];
const people = [
  {id: 'p0', display_name: 'Dr. Synthetic Alpha', short_code: 'SA', active: true, tags: ['Core']},
  {id: 'p1', display_name: 'Dr. Synthetic Beta', short_code: 'SB', active: true, tags: ['Core']},
  {id: 'p2', display_name: 'Dr. Synthetic Gamma', short_code: 'SG', active: true, tags: ['Visiting']},
  {id: 'p3', display_name: 'Dr. Synthetic Delta', short_code: 'SD', active: true, tags: ['Visiting']},
  {id: 'p4', display_name: 'Dr. Synthetic Epsilon', short_code: 'SE', active: true, tags: []},
];
const memberships = people.map((p, i) => ({id: `m${i}`, person_id: p.id, category_id: `c${i % 2}`, starts_on: '2026-01-01', ends_on: null}));
const services = [{id: 'sv0', name: 'Clinic A'}, {id: 'sv1', name: 'Clinic B'}];
const locations = [{id: 'l0', name: 'Room 1'}, {id: 'l1', name: 'Room 2'}];
const types = [
  {id: 't0', name: 'Morning', short_code: 'AM', definition: {fields: [], requirements: [{minimum: 1}]}},
  {id: 't1', name: 'Afternoon', short_code: 'PM', definition: {fields: [], requirements: [{minimum: 1}]}},
];
dom.setTypeColours?.(types);
dom.setRankColours?.(categories);

const gridCtx = {
  me: {organisation: {timezone: 'UTC', week_start: 6}, person_id: null},
  permits: () => false,
  catalogues: {people, memberships, categories, services, locations, assignment_types: types},
};
const mkPart = (id, pid, day, extra = {}) => ({
  id, person_id: pid, start: `${day}T08:00:00Z`, end: `${day}T12:00:00Z`, participation: 'staff',
  fixed: false, team_lead: false, overtime: false, segments: [], supervisor_person_id: null, ...extra,
});
const mkShift = (id, day, sv, loc, t, participants) => ({
  id, workspace_id: 'w1', assignment_type_id: t.id, location_id: loc, service_ids: [sv],
  start: `${day}T08:00:00Z`, end: `${day}T12:00:00Z`,
  locked: false, cancelled: false, closed: false, attributes: {},
  type_snapshot: t, participants,
});
const baseShifts = [
  mkShift('s0', days[0], 'sv0', 'l0', types[0], [mkPart('a0', 'p0', days[0])]),
  mkShift('s1', days[1], 'sv0', 'l0', types[0], [mkPart('a1', 'p1', days[1]), mkPart('a1b', 'p2', days[1])]),
  mkShift('s2', days[2], 'sv0', 'l1', types[1], [mkPart('a2', 'p0', days[2])]),
  mkShift('s3', days[0], 'sv1', 'l1', types[1], [mkPart('a3', 'p3', days[0])]),
  mkShift('s4', days[1], 'sv1', 'l0', types[1], [mkPart('a4', 'p1', days[1])]),
  mkShift('s5', days[3], 'sv1', 'l1', types[0], [mkPart('a5', 'p2', days[3]), mkPart('a5b', 'p4', days[3])]),
];
const mkCov = (shifts) => shifts.map(s => ({
  shift_id: s.id, required: s.cancelled ? 0 : 1, available_eligible: s.participants.length,
  places_filled: s.participants.length, places_open: s.cancelled ? 0 : Math.max(0, 1 - s.participants.length),
  status: s.cancelled ? 'cancelled' : s.participants.length >= 1 ? 'covered' : 'gap',
}));
const baseData = {
  workspace: {id: 'w1', revision: 1, status: 'draft', starts_on: days[0], ends_on: '2026-10-08', validation: {findings: [], coverage: mkCov(baseShifts)}},
  shifts: baseShifts, wishes: [],
};
const period = {unit: 'week', days, start: days[0], end: '2026-10-08', page: 0, has_previous: false, has_next: false, label: days[0]};
const hooks = () => ({
  name: p => p?.display_name || '', code: p => p?.short_code || '', details: () => {}, view: () => {},
  dnd: (chip) => { chip.classList.add('draggable'); chip.setAttribute('draggable', 'true'); return chip; },
  proposal: null, editable: true, fresh: true, selected: new Set(), onSelect: () => {}, refresh: async () => {}, tallies: true, menu: () => [],
});

const snap = (root) => {
  const drop = /^(id|for|aria-controls|aria-describedby|aria-labelledby|data-lg|data-lg-k|data-lg-key|data-lg-width|style|tabindex)$/;
  const out = [];
  const walk = (n) => {
    if (n.nodeType === 1 && n.classList.contains('view-legend')) {
      out.push('LEGEND');
      for (const li of [...n.querySelectorAll(':scope>li[data-lg-entry]')].map(l => 'LG ' + (l.dataset.lgEntry || '').replace(/^k\d+/, 'k') + ' ' + l.textContent).sort()) out.push(li);
      return;
    }
    if (n.nodeType === 3) { const t = (n.textContent || '').trim(); if (t) out.push('"' + t + '"'); return; }
    if (n.nodeType !== 1 || n.hidden) return;
    if (n.tagName === 'SVG') { out.push('<svg>'); return; }
    const cls = String(n.className || '').split(/\s+/).filter(c => c && c !== 'is-changed' && c !== 'is-new').sort().join('.');
    const attrs = Object.entries(n.attrs || {}).filter(([name]) => !drop.test(name) && name !== 'class')
      .map(([name, value]) => `${name}=${String(value).replace(/\bk\d+(?=:)/g, 'k')}`).sort().join(' ');
    out.push(`<${n.tagName.toLowerCase()}.${cls} ${attrs}>`);
    for (const k of n.childNodes) walk(k);
  };
  walk(root);
  return out;
};

let seed = 17;
const rnd = () => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed / 0x7fffffff; };
const ri = (n) => Math.floor(rnd() * n);
const pick = (a) => a[ri(a.length)];

const applyEdit = (d, kind) => {
  const live = d.shifts.filter(s => !s.cancelled);
  if (!live.length) return null;
  let s = pick(live), next = {...s, participants: s.participants.slice()};
  const day = s.start.slice(0, 10);
  if (kind === 'assign') {
    const cand = people.filter(p => !next.participants.some(x => x.person_id === p.id));
    if (!cand.length) return null;
    next.participants.push(mkPart('n' + ri(1e9), pick(cand).id, day));
  } else if (kind === 'remove') {
    const withP = live.filter(x => x.participants.length);
    if (!withP.length) return null;
    s = pick(withP); next = {...s, participants: s.participants.slice(1)};
  } else if (kind === 'last') {
    const cnt = {};
    for (const x of live) for (const p of x.participants) cnt[p.person_id] = (cnt[p.person_id] || 0) + 1;
    const ones = live.filter(x => x.participants.some(p => cnt[p.person_id] === 1));
    if (!ones.length) return null;
    s = pick(ones); next = {...s, participants: s.participants.filter(p => cnt[p.person_id] !== 1)};
  } else if (kind === 'replace') {
    const withP = live.filter(x => x.participants.length);
    if (!withP.length) return null;
    s = pick(withP);
    const cand = people.filter(p => !s.participants.some(x => x.person_id === p.id));
    if (!cand.length) return null;
    next = {...s, participants: [...s.participants.slice(1), mkPart('r' + ri(1e9), pick(cand).id, s.start.slice(0, 10))]};
  } else if (kind === 'overtime' || kind === 'team_lead') {
    const withP = live.filter(x => x.participants.length);
    if (!withP.length) return null;
    s = pick(withP);
    next = {...s, participants: s.participants.map((p, i) => i ? p : {...p, [kind]: !p[kind]})};
  } else if (kind === 'lock') {
    next.locked = !next.locked;
  } else if (kind === 'close') {
    next.cancelled = true;
  }
  const shifts = d.shifts.map(x => x.id === s.id ? next : x);
  const findings = [];
  for (const x of shifts) if (!x.cancelled && x.participants.length === 0) findings.push({code: 'HEADCOUNT', severity: 'error', shift_id: x.id, person_id: null, rule_id: null, message: 'Not enough people'});
  return {...d, workspace: {...d.workspace, revision: d.workspace.revision + 1, validation: {findings, coverage: mkCov(shifts)}}, shifts};
};

// All 25 view settings matching the reviewer's matrix (5 Week + 7 People + 10 Timeline/Counts + 3 Places/Last combos).
const settings = [
  {name: 'week service', kind: 'week'},
  {name: 'week type/person colour', kind: 'week', groupBy: 'type', colourBy: 'person'},
  {name: 'week service>type teams compact', kind: 'week', thenBy: 'type', teamRows: true, compact: true},
  {name: 'week rank colour collapsed', kind: 'week', colourBy: 'role', collapse: true},
  {name: 'week none', kind: 'week', groupBy: 'none'},
  {name: 'week places', kind: 'week', groupBy: 'location', sortBy: 'place'},
  {name: 'week last', kind: 'week', kinds: ['last', 'assign', 'close', 'lock']},
  {name: 'people rank name', kind: 'people'},
  {name: 'people rank hours', kind: 'people', sort: 'hours-desc'},
  {name: 'people none', kind: 'people', group: 'none'},
  {name: 'people team', kind: 'people', group: 'team'},
  {name: 'people tag', kind: 'people', group: 'tag'},
  {name: 'people search', kind: 'people', find: 'alpha'},
  {name: 'people collapsed', kind: 'people', collapse: true},
  {name: 'people last', kind: 'people', kinds: ['last', 'assign', 'overtime', 'lock']},
  {name: 'timeline person/day none', kind: 'grid', axes: {rows: 'person', columns: 'day', group: 'none', subgroup: 'none', cells: 'codes'}},
  {name: 'timeline person/day service', kind: 'grid', axes: {rows: 'person', columns: 'day', group: 'service', subgroup: 'none', cells: 'codes'}},
  {name: 'timeline sort hours', kind: 'grid', axes: {rows: 'person', columns: 'day', group: 'none', subgroup: 'none', cells: 'codes'}, sortBy: 'hours'},
  {name: 'timeline person rank', kind: 'grid', axes: {rows: 'person', columns: 'day', group: 'rank', subgroup: 'none', cells: 'codes'}},
  {name: 'timeline type/day', kind: 'grid', axes: {rows: 'type', columns: 'day', group: 'none', subgroup: 'none', cells: 'codes'}},
  {name: 'timeline service/day', kind: 'grid', axes: {rows: 'service', columns: 'day', group: 'none', subgroup: 'none', cells: 'codes'}},
  {name: 'counts person/day', kind: 'grid', axes: {rows: 'person', columns: 'day', group: 'none', subgroup: 'none', cells: 'counts'}},
  {name: 'counts type/day', kind: 'grid', axes: {rows: 'type', columns: 'day', group: 'none', subgroup: 'none', cells: 'counts'}},
  {name: 'counts person/type', kind: 'grid', axes: {rows: 'person', columns: 'type', group: 'none', subgroup: 'none', cells: 'counts'}},
  {name: 'counts rank/type', kind: 'grid', axes: {rows: 'rank', columns: 'type', group: 'none', subgroup: 'none', cells: 'counts'}},
];

const diffs = [];
let totalPatched = 0, totalEdits = 0, chainPatched = 0;

for (const v of settings) {
  pw.collapsed.clear();
  pp.peopleView.collapsed.clear();
  pw.weekView.onWidth = () => {};
  pw.weekView.widths = {};
  Object.assign(pw.weekView, {
    groupBy: v.groupBy || 'service', thenBy: v.thenBy || 'none', sortBy: v.sortBy || 'time',
    colourBy: v.colourBy || 'type', compact: !!v.compact, teamRows: v.teamRows ? 3 : 3,
    onlyOpen: false, onlyIssues: false, staffing: true, forPrint: false,
  });
  Object.assign(pp.peopleView, {group: v.group || 'rank', sort: v.sort || 'name', find: v.find || '', leave: false, rotations: false});

  const draw = (d) => v.kind === 'week'
    ? pw.weekGrid(gridCtx, d, d.shifts, period, () => {}, hooks())
    : v.kind === 'people'
      ? pp.peopleTimeline(gridCtx, d, d.shifts, hooks(), false, days)
      : sg.scheduleGrid(gridCtx, d, d.shifts, days, v.axes, 6, hooks());
  const patch = (root, d, ids) => v.kind === 'week'
    ? pw.patchWeekShifts(root, d, ids, {fresh: true, checking: false, rota: d.shifts, unfiltered: d.shifts})
    : v.kind === 'people'
      ? pp.patchPeopleShifts(root, d, ids, {visible: d.shifts})
      : sg.patchScheduleGridShifts(root, d, ids);

  let d = structuredClone(baseData);
  const host = dom.el('div', {}), freshHost = dom.el('div', {});
  body.append(host, freshHost);
  let root = draw(d);
  host.append(root);
  if (v.collapse) {
    const t = root.querySelector('.wk-toggle');
    t?.dispatchEvent(new Event('click', {bubbles: true}));
  }
  const gripsStart = root.querySelectorAll('.dt-resize').length;
  const steps = v.name === 'week service' || v.name === 'people rank name' ? 40 : 12;
  const kinds = v.kinds || ['assign', 'remove', 'last', 'replace', 'overtime', 'team_lead', 'lock', 'close'];
  let prevData = d;
  for (let i = 0; i < steps; i++) {
    const kind = i % 9 === 8 ? 'undo' : pick(kinds);
    const nx = kind === 'undo' ? {...prevData, workspace: {...prevData.workspace, revision: d.workspace.revision + 1}} : applyEdit(d, kind);
    if (!nx) continue;
    prevData = d;
    totalEdits++;
    const ids = ed.changedShiftIds(d, nx);
    const res = ids === null ? {patched: 0, fallback: true} : patch(root, nx, ids);
    d = nx;
    if (res.fallback) {
      root = draw(d);
      host.replaceChildren(root);
      continue;
    }
    totalPatched++;
    if (steps === 40) chainPatched++;
    await new Promise(r => setTimeout(r, 0));
    const f = draw(d);
    freshHost.replaceChildren(f);
    await new Promise(r => setTimeout(r, 0));
    const a = snap(root), b = snap(f);
    const gripsNow = root.querySelectorAll('.dt-resize').length;
    if (a.join('\n') !== b.join('\n') || gripsNow !== gripsStart) {
      let x = 0;
      while (x < a.length && x < b.length && a[x] === b[x]) x++;
      diffs.push({setting: v.name, step: i, kind, gripsStart, gripsNow, live: a.slice(x, x + 3), fresh: b.slice(x, x + 3)});
      break;
    }
    freshHost.replaceChildren();
  }
  host.remove();
  freshHost.remove();
}

console.log(JSON.stringify({settingsCount: settings.length, totalEdits, totalPatched, chainPatched, diffs}));
process.exit(0);
""")
    assert got['settingsCount'] == 25, got
    assert got['totalPatched'] > 50, got
    assert got['chainPatched'] > 20, got
    assert got['diffs'] == [], got['diffs']


def test_people_patch_clips_visible_shifts_to_period_days(client_modules):
    """People patch must clip `opts.visible` (full rota shifts passed by app.ts) to `period.days` so
    multi-week rotas patch in place without inflating period hours or falsely falling back under Sort: Hours."""
    got = _run_node(client_modules, r"""
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, innerHeight: 800, innerWidth: 1440, scrollY: 0, scrollX: 0,
  matchMedia: () => ({matches: false, addEventListener() {}}),
});
const pp = await import(PLANNER_PEOPLE);
const pw = await import(PLANNER_WEEK);
const {makeSyntheticDept} = {makeSyntheticDept: () => {
  const days = ['2027-03-01','2027-03-02','2027-03-03','2027-03-04','2027-03-05','2027-03-06','2027-03-07'];
  const people = [
    {id: 'p1', display_name: 'Alice One', active: true, code: 'A1', tags: []},
    {id: 'p2', display_name: 'Bob Two', active: true, code: 'B2', tags: []},
  ];
  const types = [{id: 't1', name: 'Clinic', short_name: 'CL', colour: 'teal', definition: {requirements: [{minimum: 1}]}}];
  const services = [{id: 'sv1', name: 'Svc 1'}];
  const locations = [{id: 'loc1', name: 'Room 1'}];
  const cats = [{id: 'c1', name: 'Clinician'}];
  const memberships = people.map(p => ({person_id: p.id, category_id: 'c1', starts_on: '2026-01-01', ends_on: null}));
  const mkS = (id, day, pid, ot = false) => ({
    id, assignment_type_id: 't1', location_id: 'loc1', service_ids: ['sv1'],
    start: day + 'T08:00:00Z', end: day + 'T12:00:00Z', cancelled: false, locked: false,
    type_snapshot: types[0],
    participants: [{id: 'a-' + id, person_id: pid, start: day + 'T08:00:00Z', end: day + 'T12:00:00Z', participation: 'staff', fixed: false, overtime: ot}],
  });
  // p1 has 1 shift in week 1 (4 h) and 3 shifts in week 3 (12 h); p2 has 2 shifts in week 1 (8 h).
  const shifts = [
    mkS('s1', '2027-03-01', 'p1', false),
    mkS('s2', '2027-03-01', 'p2', false),
    mkS('s3', '2027-03-02', 'p2', false),
    mkS('s4', '2027-03-18', 'p1', false),
    mkS('s5', '2027-03-19', 'p1', false),
    mkS('s6', '2027-03-20', 'p1', false),
  ];
  const gridCtx = {
    me: {identity_id: 'u1', roles: ['coordinator'], organisation: {timezone: 'UTC', week_start: 6, input_revision: 1, availability_revision: 1}, department: {id: 'd1'}},
    catalogues: {people, assignment_types: types, services, locations, categories: cats, memberships, rotation_types: []},
    permits: () => false,
  };
  const data = {workspace: {id: 'w1', revision: 1, status: 'draft', starts_on: '2027-03-01', ends_on: '2027-03-29', validation: {findings: [], coverage: []}}, shifts, wishes: []};
  return {gridCtx, data, days};
}};
const {gridCtx, data, days} = makeSyntheticDept();
const inPeriod = s => days.includes(s.start.slice(0, 10));
pp.peopleView.group = 'rank';
pp.peopleView.sort = 'hours-desc';
pp.peopleView.find = '';
pp.peopleView.leave = false;
pp.peopleView.rotations = false;
pp.peopleView.collapsed.clear();
pw.weekView.forPrint = false;
pw.weekView.onlyOpen = false;
pw.weekView.onlyIssues = false;
const hooks = {name: p => p?.display_name || '', code: p => p?.code || '', details: () => {}};
const root = pp.peopleTimeline(gridCtx, data, data.shifts.filter(inPeriod), hooks, false, days);
body.append(root);
const nextData = {
  ...data,
  workspace: {...data.workspace, revision: 2},
  shifts: data.shifts.map(s => s.id === 's1' ? {...s, participants: [{...s.participants[0], overtime: true}]} : s),
};
// Simulate app.ts passing the full 29-day `visibleData.shifts` (including out-of-period s4..s6)
const res = pp.patchPeopleShifts(root, nextData, ['s1'], {visible: nextData.shifts});
const p1Row = root.querySelector('.pg-row[data-row-person="p1"]');
const p1Hours = p1Row?.querySelector('.pg-hours')?.textContent?.trim();
const groupHead = root.querySelector('.pg-group .wk-count')?.textContent?.trim();
console.log(JSON.stringify({fallback: res.fallback, patched: res.patched, p1Hours, groupHead}));
process.exit(0);
""")
    assert got['fallback'] is False, got
    assert got['patched'] >= 1, got
    assert got['p1Hours'] == '4 h', got
    assert got['groupHead'] == '2 people · 12 h', got
