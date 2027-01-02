"""Compiled-client unit & CSS contract tests for Bulk clinic permissions (issue 613):
1. Opens with current & upcoming rows by default (ended rows hidden initially, current rows ordered first per person)
   with explicit Saved views and Filter controls to inspect Ended or All permissions.
2. Groups consecutive repeated person labels cleanly when ordered by person (preserving sr-only text, cellbar context,
   staging/repaint, distinct person_id separation, and full visible labels when re-sorted by another column).
3. Uses consistent tabular body font styling on date cells instead of mismatched monospace.
"""
import json
from pathlib import Path
import re
import subprocess

from tests.test_client_toast_save import FAKE_DOM

ROOT = Path(__file__).resolve().parents[1]
CSS = '\n'.join(
    (ROOT / 'apps/web/public/assets' / name).read_text(encoding='utf-8')
    for name in ('app.css', 'bulk_sheet.css')
)

SHEET_DOM = FAKE_DOM + r"""
for (const k of ['HTMLInputElement', 'HTMLSelectElement', 'HTMLTextAreaElement', 'HTMLButtonElement', 'HTMLTableElement', 'HTMLTableCellElement']) {
  if (!globalThis[k]) globalThis[k] = class extends N {};
}
const origSetAttr = N.prototype.setAttribute;
N.prototype.setAttribute = function (k, v) {
  origSetAttr.call(this, k, v);
  if (k === 'value') this.value = String(v);
};
Object.defineProperty(N.prototype, 'value', {
  get() { return this._val ?? ''; },
  set(v) { this._val = String(v ?? ''); },
  configurable: true,
});
Object.defineProperty(N.prototype, 'placeholder', {
  get() { return this.attrs.placeholder ?? ''; },
  set(v) { this.attrs.placeholder = String(v ?? ''); },
  configurable: true,
});
N.prototype.focus = function () { document.activeElement = this; };
N.prototype.scrollIntoView = function () {};
N.prototype.getBoundingClientRect = () => ({left: 0, top: 0, right: 200, bottom: 40, width: 200, height: 40});
N.prototype.getClientRects = () => [{left: 0, top: 0, right: 200, bottom: 40, width: 200, height: 40}];
if (!document.createDocumentFragment) {
  document.createDocumentFragment = () => new N('#fragment');
}
globalThis.CSS = {escape: s => String(s)};
globalThis.ResizeObserver = class { observe() {} disconnect() {} };
globalThis.getComputedStyle = () => ({getPropertyValue: () => '', paddingBlockStart: '0'});
globalThis.requestAnimationFrame = cb => { cb(0); return 0; };
globalThis.cancelAnimationFrame = () => {};
const winTarget = new EventTarget();
globalThis.window = Object.assign(winTarget, {
  setTimeout, clearTimeout, innerHeight: 900, innerWidth: 1440, scrollY: 0,
  matchMedia: globalThis.matchMedia,
});
globalThis.addEventListener = winTarget.addEventListener.bind(winTarget);
globalThis.removeEventListener = winTarget.removeEventListener.bind(winTarget);
globalThis.dispatchEvent = winTarget.dispatchEvent.bind(winTarget);
document.documentElement = Object.assign(document.createElement('html'), {clientWidth: 1440, clientHeight: 900});
const store = new Map();
globalThis.localStorage = {
  getItem: k => store.has(k) ? store.get(k) : null,
  setItem: (k, v) => { store.set(k, String(v)); },
  removeItem: k => { store.delete(k); },
  clear: () => { store.clear(); },
  key: i => [...store.keys()][i] ?? null,
  get length() { return store.size; },
};
// Support bubbling events up parentElement for EventTarget-based fake DOM.
const origDispatch = N.prototype.dispatchEvent;
N.prototype.dispatchEvent = function (ev) {
  let cur = this;
  Object.defineProperty(ev, 'target', {value: this, configurable: true});
  while (cur) {
    origDispatch.call(cur, ev);
    if (!ev.bubbles || ev.cancelBubble) break;
    cur = cur.parentElement;
  }
  return !ev.defaultPrevented;
};
// Support [attr=val] and [role^=menuitem] attribute selectors used by table_view and sheet tests.
const origMatches = N.prototype.matches;
N.prototype.matches = function (s) {
  return s.split(',').some(part => {
    const seg = part.trim().replace(/^:scope>/, '').split(/[\s>]+/).at(-1);
    if (!seg || /:hover|:modal/.test(seg)) return false;
    const eqs = [...seg.matchAll(/\[([\w-]+)(?:(\^)?=["']?([^\]"']*)["']?)?\]/g)];
    const stripped = seg.replace(/\[[^\]]*\]/g, '');
    if (stripped && !origMatches.call(this, stripped)) return false;
    return eqs.every(([, attr, prefix, val]) => {
      if (val === undefined) return attr === 'hidden' ? this.hidden : this.hasAttribute(attr);
      const got = this.getAttribute(attr);
      if (got === null) return false;
      return prefix === '^' ? got.startsWith(val) : got === val;
    });
  });
};
"""


def _run_node(client_modules, imports, body):
    import_lines = ''.join(
        f"const {alias} = await import({json.dumps((client_modules / filename).as_uri())});"
        for alias, filename in imports.items()
    )
    script = SHEET_DOM + import_lines + "\nconst out = {};\n" + body + "\nconsole.log(JSON.stringify(out));\nprocess.exit(0);\n"
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_bulk_clinic_permissions_css_uses_tabular_body_font_and_token_dividers():
    """Date cells use `.tabular` (tabular numerals in body font, never monospace) and group dividers use tokens only."""
    assert re.search(r'\.mono,\.tabular,time\{font-variant-numeric:tabular-nums\}', CSS)
    assert not re.search(r'\.tabular[^{]*\{[^}]*font-family\s*:\s*var\(--mono\)', CSS)
    assert '.sheet-grid tbody tr.sheet-before-cont>td:first-child{border-bottom-color:transparent}' in CSS
    assert '.sheet-grid tbody tr.sheet-before-start>td{border-bottom-color:var(--line-2)}' in CSS


def test_bulk_clinic_permissions_defaults_to_current_rows_first_and_reveals_ended(client_modules):
    """Issue 613: Bulk clinic permissions opens hiding ended rows, ordering current before upcoming per person,
    grouping repeated person labels cleanly, styling dates with tabular body font, and offering explicit views
    and filter controls to inspect ended or all permissions."""
    out = _run_node(
        client_modules,
        {'bulkMod': 'bulk.js', 'sheetMod': 'sheet.js', 'tableMod': 'table_view.js'},
        r"""
bulkMod.setBulkContext({
  conditionFields: () => [],
  choices: () => undefined,
  permits: (...roles) => roles.includes('credentialer'),
  labelOf: (_, id) => id,
});
ResizeObserver.prototype.unobserve = () => {};
ResizeObserver.prototype.observe = () => {};
globalThis.requestAnimationFrame = cb => { setTimeout(() => cb(0), 0); return 0; };
localStorage.setItem('rota.bulk.type', 'eligibilities');
const sampleRows = [
  {id: 'e-ended-1', revision: 1, person_id: 'p1', service_id: 's1', starts_on: '2026-01-01', ends_on: '2026-09-01', status: 'ended', 'person.display_name': 'Staff 01(test)', 'service.name': 'Clinic Alpha'},
  {id: 'e-future-1', revision: 1, person_id: 'p1', service_id: 's3', starts_on: '2026-12-01', ends_on: '2027-03-01', status: 'future', 'person.display_name': 'Staff 01(test)', 'service.name': 'Clinic Alpha'},
  {id: 'e-curr-1b', revision: 1, person_id: 'p1', service_id: 's2', starts_on: '2026-10-01', ends_on: '2026-11-01', status: 'current', 'person.display_name': 'Staff 01(test)', 'service.name': 'Clinic Beta'},
  {id: 'e-curr-1a', revision: 1, person_id: 'p1', service_id: 's1', starts_on: '2026-01-01', ends_on: null, status: 'current', 'person.display_name': 'Staff 01(test)', 'service.name': 'Clinic Alpha'},
  {id: 'e-ended-2', revision: 1, person_id: 'p2', service_id: 's1', starts_on: '2026-01-01', ends_on: '2026-08-01', status: 'ended', 'person.display_name': 'Staff 02(test)', 'service.name': 'Clinic Alpha'},
  {id: 'e-curr-2', revision: 1, person_id: 'p2', service_id: 's2', starts_on: '2026-10-01', ends_on: '2026-11-01', status: 'current', 'person.display_name': 'Staff 02(test)', 'service.name': 'Clinic Beta'},
];
globalThis.fetch = async (path, init) => {
  const reply = data => new Response(JSON.stringify(data), {headers: {'Content-Type': 'application/json'}});
  if (String(path).startsWith('/api/bulk/rows')) {
    const body = JSON.parse(init?.body || '{}');
    const status = body.selection?.where?.filters?.status || [];
    const rows = status.length ? sampleRows.filter(r => status.includes(r.status)) : sampleRows;
    return reply({rows, count: rows.length, total: rows.length});
  }
  if (String(path).startsWith('/api/table-views')) return reply({views: [], defaults: {}});
  return reply({});
};
const host = document.createElement('main');
document.body.append(host);
const ctx = {
  ready: async () => {},
  catalogues: {
    people: [{id: 'p1', display_name: 'Staff 01(test)'}, {id: 'p2', display_name: 'Staff 02(test)'}],
    services: [{id: 's1', name: 'Clinic Alpha'}, {id: 's2', name: 'Clinic Beta'}, {id: 's3', name: 'Clinic Gamma'}],
  },
};
sheetMod.bulkEditorPage(host, ctx);
for (let i = 0; i < 10; i++) await new Promise(r => setTimeout(r, 0));

const readGrid = () => {
  const tbody = host.querySelector('.sheet-grid')?.querySelector('tbody');
  const rows = tbody ? [...tbody.children] : [];
  return rows.map(tr => {
    const cells = [...tr.children];
    const first = cells[0];
    return {
      id: tr.getAttribute('data-row'),
      rowClass: tr.className,
      firstClass: first.className,
      firstHasStrong: !!first.querySelector('strong'),
      firstSrOnly: first.querySelector('.sr-only')?.textContent ?? null,
      firstText: first.textContent,
      dateClasses: [cells[1]?.className, cells[2]?.className],
      clinic: cells[3]?.textContent ?? '',
    };
  });
};

out.initialRows = readGrid();
out.savedBtnLabel = host.querySelector('.dt-saved')?.querySelector('.dt-tool-label')?.textContent ?? null;
out.savedBtnAria = host.querySelector('.dt-saved')?.getAttribute('aria-label') ?? null;

// Open Saved views menu to inspect explicit built-in views for Ended and All permissions.
host.querySelector('.dt-saved').click();
const menu = document.querySelector('.dt-saved-menu');
const menuItems = menu ? [...menu.querySelectorAll('[role=menuitemradio]')] : [];
out.builtinViews = menuItems.map(item => ({
  label: item.querySelector('.menu-label, span')?.textContent || item.textContent,
  checked: item.getAttribute('aria-checked'),
  text: item.textContent,
}));

// Switch to Ended view -> reveals ended rows explicitly.
menuItems.find(item => item.textContent.includes('Ended')).click();
for (let i = 0; i < 10; i++) await new Promise(r => setTimeout(r, 0));
out.endedRows = readGrid().map(r => r.id);

// Switch to All permissions view -> shows current, upcoming, and ended rows (current first per person).
host.querySelector('.dt-saved').click();
const menu2 = document.querySelector('.dt-saved-menu');
const menuItems2 = menu2 ? [...menu2.querySelectorAll('[role=menuitemradio]')] : [];
menuItems2.find(item => item.textContent.includes('All permissions')).click();
for (let i = 0; i < 10; i++) await new Promise(r => setTimeout(r, 0));
out.allRows = readGrid().map(r => ({id: r.id, rowClass: r.rowClass, firstHasStrong: r.firstHasStrong, firstSrOnly: r.firstSrOnly}));
""",
    )
    # Initial load: ended rows filtered out; Staff 01 current rows appear before Staff 01 future row.
    initial = out['initialRows']
    assert [r['id'] for r in initial] == ['e-curr-1a', 'e-curr-1b', 'e-future-1', 'e-curr-2'], initial
    assert out['savedBtnLabel'] == 'Current & upcoming'
    assert out['savedBtnAria'] == 'Saved views: Current & upcoming'

    # Repeated consecutive person labels grouped cleanly with sr-only accessibility preserved.
    assert initial[0]['firstHasStrong'] is True and 'cell-repeat' not in initial[0]['firstClass']
    assert initial[1]['firstHasStrong'] is False and 'cell-repeat' in initial[1]['firstClass']
    assert initial[1]['firstSrOnly'] == 'Staff 01(test)' and 'sheet-group-cont' in initial[1]['rowClass']
    assert initial[2]['firstHasStrong'] is False and 'cell-repeat' in initial[2]['firstClass']
    assert initial[2]['firstSrOnly'] == 'Staff 01(test)' and 'sheet-group-cont' in initial[2]['rowClass']
    assert initial[3]['firstHasStrong'] is True and 'sheet-group-start' in initial[3]['rowClass']

    # Date cells use consistent tabular body styling (not mono).
    for row in initial:
        for cls in row['dateClasses']:
            assert 'tabular' in cls and 'mono' not in cls, row

    # Built-in views expose Current & upcoming, Current, Ended, and All permissions with counts.
    view_texts = [v['text'] for v in out['builtinViews']]
    assert any('Current & upcoming' in t for t in view_texts), view_texts
    assert any('Ended' in t for t in view_texts), view_texts
    assert any('All permissions' in t for t in view_texts), view_texts

    # Switching to Ended and All permissions reveals historical rows cleanly.
    assert out['endedRows'] == ['e-ended-1', 'e-ended-2']
    assert [r['id'] for r in out['allRows']] == [
        'e-curr-1a', 'e-curr-1b', 'e-future-1', 'e-ended-1', 'e-curr-2', 'e-ended-2',
    ]
    assert out['allRows'][3]['firstSrOnly'] == 'Staff 01(test)' and not out['allRows'][3]['firstHasStrong']
    assert out['allRows'][4]['firstHasStrong'] is True and 'sheet-group-start' in out['allRows'][4]['rowClass']
    assert out['allRows'][5]['firstSrOnly'] == 'Staff 02(test)' and not out['allRows'][5]['firstHasStrong']


def test_sheet_grid_person_grouping_respects_resorting_distinct_ids_and_staging(client_modules):
    """Re-sorting by another column restores every visible person label; distinct people with identical names stay
    separate; staging an edit on a continuation row keeps sr-only grouping and cellbar context intact."""
    out = _run_node(
        client_modules,
        {'bulkMod': 'bulk.js', 'sheetMod': 'sheet.js'},
        r"""
bulkMod.setBulkContext({
  conditionFields: () => [],
  choices: () => undefined,
  permits: () => true,
  labelOf: (_, id) => id,
});
sheetMod.setSheetContext({
  catalogues: {
    people: [
      {id: 'p1', display_name: 'Sam Twin'},
      {id: 'p2', display_name: 'Sam Twin'},
    ],
    services: [
      {id: 's1', name: 'Clinic Alpha'},
      {id: 's2', name: 'Clinic Beta'},
    ],
  },
});
const rows = [
  {id: 'r1', revision: 1, person_id: 'p1', service_id: 's1', starts_on: '2026-10-01', ends_on: '2026-11-01', 'person.display_name': 'Sam Twin', 'service.name': 'Clinic Alpha'},
  {id: 'r2', revision: 1, person_id: 'p1', service_id: 's2', starts_on: '2026-10-01', ends_on: '2026-11-01', 'person.display_name': 'Sam Twin', 'service.name': 'Clinic Beta'},
  {id: 'r3', revision: 1, person_id: 'p2', service_id: 's1', starts_on: '2026-10-01', ends_on: '2026-11-01', 'person.display_name': 'Sam Twin', 'service.name': 'Clinic Alpha'},
];

const inspect = grid => [...grid.querySelector('tbody').children].map(tr => {
  const td0 = tr.children[0];
  return {
    id: tr.getAttribute('data-row'),
    rowClass: tr.className,
    firstClass: td0.className,
    hasStrong: !!td0.querySelector('strong'),
    srOnly: td0.querySelector('.sr-only')?.textContent ?? null,
  };
});

// Ordered by person: r2 continues p1, while r3 is a different person_id with the same name and starts a new group.
const byPerson = sheetMod.sheetGrid({collection: 'eligibilities', table: 't1', rows, refresh: () => {}, sort: ['person.display_name', 'asc']});
document.body.append(byPerson);
out.byPerson = inspect(byPerson);

// Staging an edit on continuation row r2 triggers repaint() and preserves grouping + sr-only label.
byPerson.stage([{row: rows[1], key: 'ends_on', value: '2026-12-01'}]);
out.afterStage = inspect(byPerson);
// Focusing a cell on continuation row r2 still displays the person's full name in the cell bar.
const contDateCell = byPerson.querySelector('tbody').children[1].children[2];
contDateCell.dispatchEvent(new Event('focusin', {bubbles: true}));
out.contCellbarRef = byPerson.querySelector('.cellbar')?.querySelector('.ref')?.textContent ?? null;

// Re-sorted by Clinic: every row shows its full visible person label (no suppressed repeats).
const byClinic = sheetMod.sheetGrid({collection: 'eligibilities', table: 't2', rows, refresh: () => {}, sort: ['service.name', 'asc']});
document.body.append(byClinic);
out.byClinic = inspect(byClinic);
""",
    )
    assert out['byPerson'][0]['hasStrong'] is True
    assert out['byPerson'][1]['hasStrong'] is False and out['byPerson'][1]['srOnly'] == 'Sam Twin'
    assert 'sheet-group-cont' in out['byPerson'][1]['rowClass']
    # Distinct person_id with identical name is NOT merged into the previous person's group.
    assert out['byPerson'][2]['hasStrong'] is True and 'sheet-group-start' in out['byPerson'][2]['rowClass']

    # Staging on continuation row keeps repeat suppression and sr-only text after repaint().
    assert 'row-staged' in out['afterStage'][1]['rowClass']
    assert out['afterStage'][1]['hasStrong'] is False and out['afterStage'][1]['srOnly'] == 'Sam Twin'
    assert 'cell-repeat' in out['afterStage'][1]['firstClass']
    assert out['contCellbarRef'] == 'Sam Twin · Until (included)'

    # Re-sorted by another column: all rows show visible strong person labels, zero repeat suppression.
    assert all(r['hasStrong'] and 'cell-repeat' not in r['firstClass'] and r['srOnly'] is None for r in out['byClinic']), out['byClinic']
