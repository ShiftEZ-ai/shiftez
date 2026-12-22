"""Rendering-budget and behavioral-parity tests for Lane G (60fps grid drawing, virtualization & CSS).

Locks in work-done guarantees deterministically (DOM node counts, object-identity preservation, zero per-cell
container query roots, in-place collapse and single-shift patch parity) without wall-clock flakiness.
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
N.prototype.scrollTo = function() {};
N.prototype.scrollIntoView = function() {};
const extBaseMatches = N.prototype.matches;
N.prototype.matches = function(s) {
  if (s === ':disabled') return !!this.disabled;
  return s.split(',').some(part => {
    const p = part.trim();
    if (p === ':disabled') return !!this.disabled;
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
    # Universal :not() selector on .people-grid replaced by explicit class list.
    assert '.people-grid :not(.pg-name,.pg-name *)' not in no_comments
    assert '.people-grid :is(.pg-day,.pg-cell,.pg-hours,.pg-tot,.pg-group-head,.pg-chip,.pg-more,.pg-open)' in no_comments
    # Grid-level column-width classes and virtualization spacer exist.
    for selector in (
        '.wk-grid.wk-pill-narrow',
        '.wk-grid.wk-pill-tight',
        '.wk-grid.wk-day-narrow',
        '.people-grid.pg-col-tight',
        '.people-grid.uniform.pg-col-wide',
        '.pg-vspacer{',
        'content-visibility:auto;contain-intrinsic-size:auto 36px',
    ):
        assert selector in no_comments, f'Missing expected selector/rule in app.css: {selector}'


def test_people_timeline_virtualizes_260_people_by_62_days_and_collapses_in_place(client_modules):
    got = _run_node(client_modules, r"""
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, innerHeight: 800, innerWidth: 1440, scrollY: 0, scrollX: 0,
  matchMedia: () => ({matches: false, addEventListener() {}}),
});
const pw = await import(PLANNER_WEEK);
const pp = await import(PLANNER_PEOPLE);

const PEOPLE_N = 260, DAYS_N = 62, RANKS_N = 4;
const categories = Array.from({length: RANKS_N}, (_, i) => ({id: `c${i}`, name: `Rank ${i}`, short_code: `R${i}`}));
const people = Array.from({length: PEOPLE_N}, (_, i) => ({
  id: `p${i}`, display_name: `Synthetic Doctor ${String(i).padStart(3, '0')}`, short_code: `D${i}`, active: true, tags: [],
}));
const memberships = people.map((p, i) => ({id: `m${i}`, person_id: p.id, category_id: `c${i % RANKS_N}`, starts_on: '2026-01-01', ends_on: null}));
const days = Array.from({length: DAYS_N}, (_, i) => {
  const d = new Date(Date.UTC(2026, 9, 1 + i));
  return d.toISOString().slice(0, 10);
});
const shifts = [];
for (let i = 0; i < 520; i++) {
  const day = days[i % DAYS_N];
  const pid = people[i % PEOPLE_N].id;
  shifts.push({
    id: `s${i}`, workspace_id: 'w1', assignment_type_id: 't1', location_id: 'l1', service_ids: ['sv1'],
    start: `${day}T08:00:00Z`, end: `${day}T12:00:00Z`,
    locked: false, cancelled: false, closed: false, attributes: {},
    type_snapshot: {name: 'Clinic AM', short_code: 'AM', definition: {fields: [], requirements: [{minimum: 1}]}},
    participants: [{id: `a${i}`, person_id: pid, start: `${day}T08:00:00Z`, end: `${day}T12:00:00Z`, participation: 'staff'}],
  });
}
const gridCtx = {
  me: {identity_id: 'id1', organisation: {timezone: 'UTC', week_start: 6, input_revision: 1, availability_revision: 1}, department: {}, person_id: null},
  permits: () => false,
  catalogues: {people, categories, memberships, locations: [{id: 'l1', name: 'Room 1'}], services: [{id: 'sv1', name: 'Clinic'}], assignment_types: [{id: 't1', name: 'Clinic AM', short_code: 'AM'}], rotation_types: []},
};
const data = {
  workspace: {id: 'w1', revision: 1, status: 'draft', starts_on: days[0], ends_on: '2026-12-03', validation: {findings: [], coverage: [], quota_report: {rows: []}}},
  shifts, wishes: [],
};
pp.peopleView.leave = false;
pp.peopleView.rotations = false;
pp.peopleView.group = 'rank';
pp.peopleView.collapsed.clear();
pw.weekView.forPrint = false;

let openedShiftId = null;
const root = pp.peopleTimeline(gridCtx, data, shifts, {
  name: p => p?.display_name || '', code: p => p?.short_code || '', details: s => { openedShiftId = s.id; },
}, false, days);
body.append(root);
const scroller = root.querySelector('.week-scroller');
const grid = root.querySelector('.people-grid');
const initialStats = grid.virtualStats();
const initialMountedRows = grid.querySelectorAll('.pg-row.person-group').length;
const initialMountedCells = grid.querySelectorAll('.pg-cell').length;

// Delegated click on a chip triggers hooks.details without per-chip listeners.
const firstChip = [...grid.querySelectorAll('.pg-chip')].find(n => n.tagName === 'BUTTON');
firstChip.dispatchEvent(new Event('click', {bubbles: true}));

// Scroll mid-way down the 260-person grid and repaint virtual window.
scroller.clientHeight = 700;
scroller.scrollTop = 4500;
grid.paintVirtual();
const scrolledStats = grid.virtualStats();
const scrolledPeople = [...grid.querySelectorAll('.pg-row.person-group')].map(r => r.dataset.rowPerson);
const spacers = [...grid.querySelectorAll('.pg-vspacer')];
const topSpacerVar = spacers[0].style.getPropertyValue('--pg-spacer');
const botSpacerVar = spacers[1].style.getPropertyValue('--pg-spacer');

// Scroll back to top and collapse first group in place: exact same grid DOM node identity (zero teardown).
scroller.scrollTop = 0;
grid.paintVirtual();
const toggle = grid.querySelector('.pg-group .wk-toggle');
const beforeCollapseTotal = grid.virtualStats().total;
toggle.dispatchEvent(new Event('click', {bubbles: true}));
const afterCollapseGrid = root.querySelector('.people-grid');
const afterCollapseTotal = afterCollapseGrid.virtualStats().total;
const afterCollapseExpanded = toggle.getAttribute('aria-expanded');
toggle.dispatchEvent(new Event('click', {bubbles: true}));
const afterReexpandTotal = root.querySelector('.people-grid').virtualStats().total;

// Print mode bypasses virtualization and renders all 260 rows synchronously.
pw.weekView.forPrint = true;
const printRoot = pp.peopleTimeline(gridCtx, data, shifts, {
  name: p => p?.display_name || '', code: p => p?.short_code || '', details: () => {},
}, false, days);
pw.weekView.forPrint = false;
const printStats = printRoot.querySelector('.people-grid').virtualStats();
const printRows = printRoot.querySelectorAll('.pg-row.person-group').length;

console.log(JSON.stringify({
  initialStats,
  initialMountedRows,
  initialMountedCells,
  openedShiftId,
  scrolledStats,
  scrolledCount: scrolledPeople.length,
  scrolledHasLatePerson: scrolledPeople.some(id => Number(id.slice(1)) > 80),
  topSpacerVar,
  botSpacerVar,
  sameGridOnCollapse: grid === afterCollapseGrid,
  beforeCollapseTotal,
  afterCollapseTotal,
  afterCollapseExpanded,
  afterReexpandTotal,
  printStats,
  printRows,
}));
""")
    assert got['initialStats']['virtualized'] is True
    assert got['initialStats']['total'] == 264  # 260 people + 4 rank headers
    # Only the visible viewport + AHEAD window (~35-45 rows) is mounted, NEVER all 260 rows (16,120 cells)!
    assert 15 <= got['initialMountedRows'] <= 60, got
    assert got['initialMountedCells'] <= 60 * 62, got
    assert got['openedShiftId'] is not None
    assert got['scrolledStats']['virtualized'] is True
    assert 15 <= got['scrolledCount'] <= 60, got
    assert got['scrolledHasLatePerson'] is True, got
    assert got['topSpacerVar'].endswith('px') and float(got['topSpacerVar'][:-2]) > 0
    assert got['botSpacerVar'].endswith('px') and float(got['botSpacerVar'][:-2]) > 0
    # In-place group collapse keeps the exact same .people-grid node and shrinks total entries by 65 people.
    assert got['sameGridOnCollapse'] is True
    assert got['afterCollapseExpanded'] == 'false'
    assert got['afterCollapseTotal'] == got['beforeCollapseTotal'] - 65
    assert got['afterReexpandTotal'] == got['beforeCollapseTotal']
    # Print mode renders all 260 rows synchronously without virtualization.
    assert got['printStats']['virtualized'] is False
    assert got['printRows'] == 260


def test_week_grid_in_place_collapse_and_single_shift_patch_parity(client_modules):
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

const services = Array.from({length: 5}, (_, i) => ({id: `sv${i}`, name: `Clinic ${i}`}));
const locations = Array.from({length: 10}, (_, i) => ({id: `l${i}`, name: `Room ${i}`}));
const people = Array.from({length: 20}, (_, i) => ({id: `p${i}`, display_name: `Dr. Synthetic ${i}`, short_code: `S${i}`}));
const days = ['2026-10-04', '2026-10-05', '2026-10-06', '2026-10-07', '2026-10-08', '2026-10-09', '2026-10-10'];
const shifts = [];
const coverage = [];
for (let g = 0; g < 5; g++) {
  for (let r = 0; r < 4; r++) {
    for (let di = 0; di < days.length; di++) {
      const id = `s_${g}_${r}_${di}`;
      const d = days[di];
      const hasPerson = !(g === 0 && r === 0 && di === 0);
      shifts.push({
        id, workspace_id: 'w1', assignment_type_id: `t${r}`, location_id: `l${g * 2 + (r % 2)}`, service_ids: [`sv${g}`],
        start: `${d}T08:00:00Z`, end: `${d}T12:00:00Z`,
        locked: false, cancelled: false, closed: false, attributes: {},
        type_snapshot: {name: `Duty ${r}`, short_code: `D${r}`, definition: {fields: [], requirements: [{minimum: 1}]}},
        participants: hasPerson ? [{id: `a_${id}`, person_id: `p${(g + r + di) % 20}`, start: `${d}T08:00:00Z`, end: `${d}T12:00:00Z`, participation: 'staff'}] : [],
      });
      coverage.push({shift_id: id, required: 1, available_eligible: hasPerson ? 1 : 0, places_open: hasPerson ? 0 : 1, status: hasPerson ? 'covered' : 'gap'});
    }
  }
}
const gridCtx = {
  me: {organisation: {timezone: 'UTC', week_start: 6}, person_id: null},
  catalogues: {people, locations, services, assignment_types: [], memberships: [], categories: []},
};
const data = {
  workspace: {id: 'w1', revision: 1, status: 'draft', starts_on: days[0], ends_on: '2026-10-11', validation: {findings: [], coverage}},
  shifts, wishes: [],
};
const period = {days, page: 0, has_previous: false, has_next: false, unit: 'week'};
const hooksFor = d => ({
  name: p => p?.display_name || '', code: p => p?.short_code || '', details: () => {}, dnd: n => n, proposal: null,
  editable: true, fresh: true, selected: new Set(), onSelect: () => {}, refresh: async () => {}, tallies: true,
  live: () => d,
});

const root = pw.weekGrid(gridCtx, data, data.shifts, period, () => {}, hooksFor(data));
body.append(root);
const grid = root.querySelector('.wk-grid');

// 1. In-place group collapse: exact same .wk-grid node identity and exact same child row nodes hidden/shown.
const toggles = [...grid.querySelectorAll('.wk-group .wk-toggle')];
const rowNodesBefore = [...grid.querySelectorAll('.wk-row:not(.wk-head):not(.wk-group)')];
toggles[0].dispatchEvent(new Event('click', {bubbles: true}));
const gridAfterCollapse = root.querySelector('.wk-grid');
const hiddenRowsCount = rowNodesBefore.filter(r => r.hidden).length;
toggles[0].dispatchEvent(new Event('click', {bubbles: true}));
const hiddenRowsAfterExpand = rowNodesBefore.filter(r => r.hidden).length;
const allSameRowNodes = [...grid.querySelectorAll('.wk-row:not(.wk-head):not(.wk-group)')].every((r, i) => r === rowNodesBefore[i]);

// 2. In-place single-shift patch: fill s_0_0_0 (0 -> 1 assigned, 0 open).
const targetId = 's_0_0_0';
const cellFor = (g, id) => [...g.querySelectorAll('.wk-cell')].find(c => c.dataset.session === id);
const targetCellBefore = cellFor(grid, targetId);
const otherCellBefore = cellFor(grid, 's_1_0_1');
const nextShifts = data.shifts.map(s => s.id === targetId ? {
  ...s,
  participants: [{id: 'a_new', person_id: 'p5', start: s.start, end: s.end, participation: 'staff'}],
} : s);
const nextCoverage = coverage.map(c => c.shift_id === targetId ? {shift_id: targetId, required: 1, available_eligible: 1, places_open: 0, status: 'covered'} : c);
const nextData = {
  ...data,
  workspace: {...data.workspace, revision: 2, validation: {findings: [], coverage: nextCoverage}},
  shifts: nextShifts,
};
const changed = ed.changedShiftIds(data, nextData);
const patchRes = pw.patchWeekShifts(root, nextData, changed);
const targetCellAfter = cellFor(grid, targetId);
const otherCellAfter = cellFor(grid, 's_1_0_1');
const patchedText = targetCellAfter.textContent;
const patchedDayCov = [...grid.querySelectorAll('.wk-day')][0].querySelector('.wk-cov').textContent;
const patchedGroupSum = [...grid.querySelectorAll('.wk-group')][0].querySelectorAll('.wk-cell')[0].textContent;

// Compare against a fresh full draw of nextData for exact parity!
const freshRoot = pw.weekGrid(gridCtx, nextData, nextData.shifts, period, () => {}, hooksFor(nextData));
const freshGrid = freshRoot.querySelector('.wk-grid');
const freshText = cellFor(freshGrid, targetId).textContent;
const freshDayCov = [...freshGrid.querySelectorAll('.wk-day')][0].querySelector('.wk-cov').textContent;
const freshGroupSum = [...freshGrid.querySelectorAll('.wk-group')][0].querySelectorAll('.wk-cell')[0].textContent;

// 3. Structural change (moving shift to another day) returns null / fallback: true.
const movedData = {
  ...nextData,
  shifts: nextData.shifts.map(s => s.id === targetId ? {...s, start: '2026-10-05T08:00:00Z', end: '2026-10-05T12:00:00Z'} : s),
};
const movedChanged = ed.changedShiftIds(nextData, movedData);
const movedPatch = pw.patchWeekShifts(root, movedData, [targetId]);

console.log(JSON.stringify({
  sameGridOnCollapse: grid === gridAfterCollapse,
  hiddenRowsCount,
  hiddenRowsAfterExpand,
  allSameRowNodes,
  changed,
  patchRes,
  sameTargetCellElement: targetCellBefore === targetCellAfter,
  sameUntouchedCellElement: otherCellBefore === otherCellAfter,
  patchedHasNewPerson: patchedText.includes('Dr. Synthetic 5'),
  parityCellText: patchedText === freshText,
  parityDayCov: patchedDayCov === freshDayCov,
  parityGroupSum: patchedGroupSum === freshGroupSum,
  patchedDayCov,
  patchedGroupSum,
  movedChanged,
  movedPatch,
}));
""")
    assert got['sameGridOnCollapse'] is True
    assert got['hiddenRowsCount'] == 4
    assert got['hiddenRowsAfterExpand'] == 0
    assert got['allSameRowNodes'] is True
    assert got['changed'] == ['s_0_0_0']
    assert got['patchRes'] == {'patched': 1, 'fallback': False}
    assert got['sameTargetCellElement'] is True
    assert got['sameUntouchedCellElement'] is True
    assert got['patchedHasNewPerson'] is True
    assert got['parityCellText'] is True
    assert got['parityDayCov'] is True
    assert got['parityGroupSum'] is True
    assert got['movedChanged'] is None
    assert got['movedPatch'] == {'patched': 0, 'fallback': True}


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

console.log(JSON.stringify({sameGrid, hiddenCount, shownAgain, patchRes, p1Hours, p2Hours}));
""")
    assert got['sameGrid'] is True
    assert got['hiddenCount'] == 2
    assert got['shownAgain'] == 2
    assert got['patchRes']['fallback'] is False and got['patchRes']['patched'] >= 2
    assert got['p1Hours'] == '0 h'
    assert got['p2Hours'] == '8 h'


def test_roving_structural_navigation_skips_hidden_rows(client_modules):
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

console.log(JSON.stringify({right, down, up, endRow, homeRow, ctrlEnd, ctrlHome}));
""")
    assert got == {
        'right': 'r0_1',
        'down': 'r2_1',
        'up': 'r0_1',
        'endRow': 'r0_2',
        'homeRow': 'r0_0',
        'ctrlEnd': 'r2_2',
        'ctrlHome': 'r0_0',
    }, got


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
