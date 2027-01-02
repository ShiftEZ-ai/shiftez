"""Compiled-client and static CSS/source guard tests for shared collection-toolbar slot order.

Enforces the DESIGN.md collection-toolbar contract across Schedule, Requests, and Insights
(Fairness, Workload, Exports) at desktop and phone widths:
1. Named slots (`saved`, `period`, `context`, `search`, `filter`, `group`, `sort`, `view`, `actions`)
   enforce canonical DOM/Tab order structurally and throw when a control lands in the wrong slot.
2. Zero CSS `order:` overrides apply to any collection toolbar or its children at desktop, narrow
   container, or phone widths (WCAG 2.2 SC 2.4.3 visual order matches reading/Tab order).
3. Layout choices (such as Schedule's phone Agenda / Grid switch) live inside View settings, and
   primary Add actions (Add session / New rota) live outside the collection toolbar in `.planner-bar`.
4. Insights shares one `Version` scope control (`publicationSource`) across Fairness, Workload, and
   Exports, while Fairness keeps its `Measure` control visible in the toolbar's `context` slot.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from tests.test_client_empty_picker_next_steps import PICKER_DOM
from tests.test_client_phone_saved_view_toolbar import _collect_rules

ROOT = Path(__file__).resolve().parents[1]
WEB_SRC = ROOT / 'apps/web/src'
APP_CSS_PATH = ROOT / 'apps/web/public/assets/app.css'


def _run_node(client_modules: Path, body: str) -> dict:
    script = (
        PICKER_DOM
        + r"""
globalThis.Element = N;
globalThis.HTMLElement = N;
globalThis.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
globalThis.window.matchMedia = globalThis.matchMedia;
globalThis.requestAnimationFrame = fn => setTimeout(fn, 0);
globalThis.MutationObserver = class { observe() {} disconnect() {} };
globalThis.location = { hash: '#insights/fairness', search: '', pathname: '/' };
Object.defineProperty(N.prototype, 'placeholder', {
  get() { return this.attrs.placeholder ?? ''; },
  set(v) { this.attrs.placeholder = String(v); },
  configurable: true,
});
const baseMatches = N.prototype.matches;
N.prototype.matches = function(selector) {
  return selector.split(',').some(raw => {
    const part = raw.trim();
    if (/^h[1-6]$/.test(part)) return this.tagName === part.toUpperCase();
    if (part.startsWith('.')) {
      const cls = part.slice(1).split('.')[0];
      return this.classList.contains(cls);
    }
    return baseMatches.call(this, part);
  });
};
"""
        + f"const MODULE_DIR = {json.dumps(str(client_modules))};\n"
        + "const { pathToFileURL } = await import('node:url');\n"
        + "const loadModule = file => import(pathToFileURL(MODULE_DIR + '/' + file).href);\n"
        + body
    )
    proc = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_named_slots_enforce_order_and_reject_misplaced_controls(client_modules):
    got = _run_node(client_modules, r"""
const domModule = await loadModule('dom.js');
const tableModule = await loadModule('table_view.js');

// Pass spec properties deliberately scrambled: emitted DOM order must follow TOOLBAR_SLOTS.
const bar = tableModule.collectionToolbar({
  label: 'Schedule',
  key: 'schedule-order-check',
  actions: [domModule.el('button', { type: 'button', class: 'button secondary' }, 'Export')],
  view: { build: () => {} },
  sort: { options: [{ key: 'type', label: 'Duty type' }], value: () => null, set: () => {} },
  group: { options: [{ key: 'service', label: 'Clinic' }], value: () => 'service', set: () => {} },
  filter: { count: () => 0, clear: () => {}, build: () => {} },
  search: { value: '', label: 'Search sessions', placeholder: 'Search', onInput: () => {} },
  context: [domModule.select('Measure', [{ value: 'duties', label: 'Duties' }], 'duties').wrap],
  period: [domModule.el('div', { class: 'wk-nav' }, domModule.el('strong', {}, '4-10 Oct'))],
  saved: { name: () => 'Default view', dirty: () => false, items: () => [] },
});

const emittedSlots = bar.root.children.map(n => n.attrs['data-toolbar-slot'] || '');

const expectReject = (name, spec) => {
  try {
    tableModule.collectionToolbar({ label: name, ...spec });
    return { name, rejected: false, error: '' };
  } catch (err) {
    return { name, rejected: true, error: String(err.message || err) };
  }
};

const rejections = [
  expectReject('layout-in-period', {
    period: [domModule.el('div', { class: 'pv-range', role: 'radiogroup', 'aria-label': 'Calendar layout' })],
  }),
  expectReject('layout-in-context', {
    context: [domModule.el('div', { class: 'dt-layouts', role: 'radiogroup', 'aria-label': 'Layout' })],
  }),
  expectReject('layout-in-actions', {
    actions: [domModule.el('div', { role: 'radiogroup', 'aria-label': 'Calendar layout' })],
  }),
  expectReject('add-session-in-actions', {
    actions: [domModule.button('Add session', () => {}, 'primary add-session')],
  }),
  expectReject('primary-in-period', {
    period: [domModule.button('New rota', () => {}, 'primary')],
  }),
  expectReject('primary-in-context', {
    context: [domModule.button('New rota', () => {}, 'primary')],
  }),
  expectReject('period-in-context', {
    context: [domModule.el('div', { class: 'wk-nav' })],
  }),
  expectReject('period-in-actions', {
    actions: [domModule.el('div', { class: 'dt-period' })],
  }),
  expectReject('date-range-in-context', {
    context: [domModule.el('div', { class: 'field date-range' })],
  }),
  expectReject('saved-in-context', {
    context: [domModule.el('button', { type: 'button', class: 'dt-tool dt-saved' }, 'Default view')],
  }),
  expectReject('search-in-period', {
    period: [domModule.el('label', { class: 'dt-search-wrap' })],
  }),
  expectReject('view-settings-in-period', {
    period: [domModule.el('button', { type: 'button', class: 'dt-tool dt-glyph', 'aria-label': 'View settings' })],
  }),
  expectReject('filter-in-actions', {
    actions: [domModule.el('button', { type: 'button', class: 'dt-tool', 'aria-label': 'Filter' })],
  }),
  expectReject('spacer-in-period', {
    period: [domModule.el('span', { class: 'grow' })],
  }),
];

console.log(JSON.stringify({
  toolbarSlots: [...tableModule.TOOLBAR_SLOTS],
  emittedSlots,
  rejections,
}));
process.exit(0);
""")
    assert got['toolbarSlots'] == ['saved', 'period', 'context', 'search', 'filter', 'group', 'sort', 'view', 'actions']
    assert got['emittedSlots'] == [
        'saved', 'period', 'context', 'search', 'filter', 'group', 'sort', 'view', 'actions', 'filtered',
    ]
    for case in got['rejections']:
        assert case['rejected'] is True, f"Expected slot guard to reject {case['name']}"
        assert case['error'], case


def test_schedule_requests_and_insights_rendered_slot_order_and_view_settings_layout(client_modules):
    got = _run_node(client_modules, r"""
const emptyDist = { metric: 'duties', unit: 'duties', basis: 'reference', share_by: 'available_days', people: [] };
const goalsPayload = {
  workspace: { id: 'w-1', name: 'October rota', starts_on: '2026-10-01', ends_on: '2026-11-01', status: 'published' },
  schedule: null,
  score_trend: [],
  goals: [],
};
const expPayload = {
  rows: [{ person_id: 'p1', name: 'Staff 01' }, { person_id: 'p2', name: 'Staff 02' }],
  cols: [{ person_id: 'p1', name: 'Staff 01' }, { person_id: 'p2', name: 'Staff 02' }],
  cells: [[0, 1], [1, 0]],
};
globalThis.fetch = async path => {
  const url = String(path);
  if (url.startsWith('/api/table-views')) return json({ views: [] });
  if (url.startsWith('/api/home/rotas')) return json({ workspaces: [goalsPayload.workspace] });
  if (url.startsWith('/api/fairness/goals')) return json(goalsPayload);
  if (url.startsWith('/api/fairness/distribution')) return json(emptyDist);
  if (url.startsWith('/api/fairness/exposure')) return json(expPayload);
  return json({});
};

const apiModule = await loadModule('api.js');
const domModule = await loadModule('dom.js');
const tableModule = await loadModule('table_view.js');
const viewSettingsModule = await loadModule('view_settings.js');
const fairnessModule = await loadModule('fairness.js');
apiModule.clearSessionState();
fairnessModule.resetFairness();
tableModule.clearTableViews();

const slotSequence = bar =>
  bar.children
    .filter(n => !n.hidden && !n.classList.contains('grow') && !n.classList.contains('dt-changed-slot') && !n.classList.contains('dt-count') && !n.classList.contains('dt-foot-status') && !n.classList.contains('dt-foot-extra'))
    .map(n => n.attrs['data-toolbar-slot'] || '');
const lastSlot = bar => bar.children.at(-1)?.attrs?.['data-toolbar-slot'] || '';

// 1. Schedule View settings carries phone Calendar layout (Agenda / Grid) and omits it on desktop.
let currentCalLayout = 'agenda';
const baseVsSpec = {
  name: null,
  rename: () => {},
  layout: () => 'calendar',
  layouts: [['calendar', 'Calendar'], ['coverage', 'Coverage'], ['list', 'List']],
  layoutHint: () => '',
  setLayout: () => {},
  range: () => 'week',
  ranges: [['day', 'Day'], ['week', 'Week'], ['month', 'Month']],
  setRange: () => {},
  custom: { value: () => 7, set: () => {} },
  days: { weekdays: () => null, setWeekdays: () => {}, weekStart: () => null, departmentStart: 0, setWeekStart: () => {}, window: () => null, setWindow: () => {} },
  label: { value: () => ({ parts: ['short'], separator: 'dot', honorific: 'dr' }), set: () => {}, preview: () => 'Staff 01', part: () => 'Staff 01' },
  properties: { value: () => [{ key: 'label', on: true }], set: () => {} },
  layers: { hint: () => 'Published', build: () => {} },
  saved: () => 'none',
  saveAs: () => {},
  update: async () => {},
  reset: () => {},
  sync: () => {},
};
const phoneVsPanel = domModule.el('div', {});
viewSettingsModule.viewSettings({
  ...baseVsSpec,
  calendarLayout: { value: () => currentCalLayout, set: k => { currentCalLayout = k; } },
}, phoneVsPanel, () => {});
const phoneCalGroup = phoneVsPanel.all().find(n => n.attrs.role === 'radiogroup' && n.attrs['aria-label'] === 'Calendar layout');
const phoneCalRadios = (phoneCalGroup?.all() || []).filter(n => n.attrs.role === 'radio').map(n => ({
  text: n.textContent.trim(),
  checked: n.attrs['aria-checked'],
}));
const gridRadio = (phoneCalGroup?.all() || []).find(n => n.attrs.role === 'radio' && n.textContent.trim() === 'Grid');
gridRadio?.click();

const desktopVsPanel = domModule.el('div', {});
viewSettingsModule.viewSettings(baseVsSpec, desktopVsPanel, () => {});
const desktopHasCalGroup = desktopVsPanel.all().some(n => n.attrs.role === 'radiogroup' && n.attrs['aria-label'] === 'Calendar layout');

// 2. Requests table emits exact slot order with Wish calendar in actions after View settings.
const reqLinkChip = domModule.el('span', { class: 'request-link-chips' }, domModule.el('button', { type: 'button', class: 'dt-chip' }, 'Type: Leave'));
const reqWishes = domModule.el(
  'div',
  { class: 'request-wishes', role: 'group', 'aria-label': 'Wish points' },
  domModule.el('span', { class: 'request-wish-summary' }, 'Wish points: 1 of 4 used'),
  domModule.el('button', { type: 'button', class: 'dt-tool', 'aria-label': 'Wish calendar' }, 'Wish calendar'),
);
const requestsTable = tableModule.dataTable({
  id: 'requests-slot-order',
  noun: ['request', 'requests'],
  rows: [{ id: 'r1', type: 'Leave', person: 'Staff 01', status: 'Waiting' }],
  rowId: r => r.id,
  controls: [reqLinkChip],
  actions: [reqWishes],
  columns: [
    { key: 'type', label: 'Type', text: r => r.type, facet: r => r.type, cell: r => r.type },
    { key: 'person', label: 'Person', text: r => r.person, cell: r => r.person },
    { key: 'status', label: 'Status', text: r => r.status, facet: r => r.status, cell: r => r.status },
  ],
});
const requestsBar = requestsTable.root.querySelector('.dt-toolbar');

// 3. Fairness mounts shared Version scope control in its header and keeps Measure visible in toolbar context slot.
const fairnessHost = document.createElement('div');
document.body.append(fairnessHost);
const versionScope = domModule.select('Version', [{ value: 'pub-1', label: 'October rota · 1-31 Oct 2026' }], 'pub-1');
versionScope.wrap.dataset.insightsScope = 'version';
await fairnessModule.fairnessPage(
  {
    me: { organisation: { timezone: 'UTC', week_start: 6 }, department: { name: 'Department' }, role: 'coordinator' },
    catalogues: {
      people: [{ id: 'p1', display_name: 'Staff 01' }, { id: 'p2', display_name: 'Staff 02' }],
      assignment_types: [], services: [], locations: [],
      categories: [{ id: 'cat-1', name: 'Rank A' }],
      capabilities: [], programmes: [], rotation_types: [], cohorts: [],
    },
    ready: async () => {}, refresh: async () => {}, navigate() {}, setWorkspace() {},
    permits: () => true,
  },
  fairnessHost,
  { scopeControl: versionScope.wrap },
);
await settle();

const fairnessHead = fairnessHost.querySelector('.section-head');
const fairnessHasVersionScope = Boolean(fairnessHead?.all().some(n => n.dataset?.insightsScope === 'version' || n.attrs['data-insights-scope'] === 'version'));
const fairnessBar = fairnessHost.querySelector('.fx-toolbar');
const fairnessSlots = slotSequence(fairnessBar);
const fairnessContextControls = fairnessBar.children
  .filter(n => n.attrs['data-toolbar-slot'] === 'context')
  .map(n => n.querySelector('label')?.textContent?.trim() || '');
const fairnessPeriodControls = fairnessBar.children
  .filter(n => n.attrs['data-toolbar-slot'] === 'period')
  .map(n => n.classList.contains('wk-nav') ? 'month-nav' : (n.querySelector('label')?.textContent?.trim() || ''));

// 4. Workload table emits exact slot order with Report breakdown in context slot.
const workloadBreakdown = domModule.select('Report breakdown', [{ value: '', label: 'Whole publication' }], '', false);
const workloadTable = tableModule.dataTable({
  id: 'workload-slot-order',
  noun: ['person', 'people'],
  panel: domModule.el('div', { class: 'panel-head' }, domModule.el('h2', { class: 'panel-title' }, 'Scheduled workload')),
  rows: [{ id: 'p1', name: 'Staff 01', hours: 12 }],
  rowId: r => r.id,
  controls: [workloadBreakdown.wrap],
  columns: [
    { key: 'name', label: 'Person', text: r => r.name, cell: r => r.name },
    { key: 'hours', label: 'Scheduled hours', num: true, sort: r => r.hours, cell: r => String(r.hours) },
  ],
});
const workloadBar = workloadTable.root.querySelector('.dt-toolbar');

console.log(JSON.stringify({
  phoneCalRadios,
  switchedCalLayout: currentCalLayout,
  desktopHasCalGroup,
  requestsSlots: slotSequence(requestsBar),
  requestsLastSlot: lastSlot(requestsBar),
  fairnessHasVersionScope,
  fairnessSlots,
  fairnessLastSlot: lastSlot(fairnessBar),
  fairnessPeriodControls,
  fairnessContextControls,
  workloadSlots: slotSequence(workloadBar),
  workloadLastSlot: lastSlot(workloadBar),
}));
process.exit(0);
""")
    # Schedule View settings holds Agenda / Grid on phone and omits it on desktop.
    assert got['phoneCalRadios'] == [
        {'text': 'Agenda', 'checked': 'true'},
        {'text': 'Grid', 'checked': 'false'},
    ]
    assert got['switchedCalLayout'] == 'grid'
    assert got['desktopHasCalGroup'] is False

    # Requests toolbar order: saved -> context -> search -> filter -> group -> sort -> view -> actions (filtered strip last).
    assert got['requestsSlots'] == [
        'saved', 'context', 'search', 'filter', 'group', 'sort', 'view', 'actions',
    ]
    assert got['requestsLastSlot'] == 'filtered'

    # Fairness shares Version scope control, separates period from context (Measure), and follows exact slot order.
    assert got['fairnessHasVersionScope'] is True
    assert got['fairnessPeriodControls'] == ['month-nav', 'Period']
    assert got['fairnessContextControls'] == ['Measure']
    assert got['fairnessSlots'] == [
        'saved', 'period', 'period', 'context', 'search', 'filter', 'group', 'sort', 'view',
    ]
    assert got['fairnessLastSlot'] == 'filtered'

    # Workload follows exact slot order with Report breakdown in context slot.
    assert got['workloadSlots'] == [
        'saved', 'context', 'search', 'sort', 'view',
    ]
    assert got['workloadLastSlot'] == 'filtered'


def test_css_has_zero_toolbar_order_overrides_and_sources_use_named_slots():
    # 1. CSS guard: no CSS `order:` rule may reorder any collection toolbar or its controls at any viewport width.
    toolbar_tokens = (
        '.dt-toolbar', '.planner-toolbar', '.fx-toolbar', '.dt-saved', '.dt-search-wrap',
        '.dt-tool', '.dt-filtered', '.request-wishes', '.wk-nav', '.dt-period', '.pv-range',
    )
    css_text = APP_CSS_PATH.read_text(encoding='utf-8') + '\n' + (APP_CSS_PATH.parent / 'fairness.css').read_text(encoding='utf-8')
    rules = _collect_rules(css_text)
    reordered = [
        (layer, ats, sel, decls['order'])
        for layer, ats, sel, decls in rules
        if 'order' in decls and any(tok in sel for tok in toolbar_tokens)
    ]
    assert not reordered, f'CSS order overrides break WCAG 2.2 SC 2.4.3 visual vs Tab toolbar order: {reordered}'

    # No toolbar layout switcher (.pv-range) or toolbar .add-session rules remain in app.css.
    assert '.pv-range' not in css_text
    assert '.planner-toolbar .add-session' not in css_text
    assert '.planner-toolbar>.add-session' not in css_text

    # 2. Source guard: zero untyped `scope:` arguments remain in any collectionToolbar call.
    for ts_file in sorted(WEB_SRC.glob('*.ts')):
        src = ts_file.read_text(encoding='utf-8')
        for match in re.finditer(r'collectionToolbar\(\{', src):
            snippet = src[match.start():match.start() + 300]
            assert not re.search(r'\bscope\s*:', snippet), (ts_file.name, snippet)

    # 3. Schedule, Planner tools, and Insights wiring guards.
    app_src = (WEB_SRC / 'app.ts').read_text(encoding='utf-8')
    planner_tools_src = (WEB_SRC / 'planner_tools.ts').read_text(encoding='utf-8')
    assert 'weekLayoutSwitch' not in planner_tools_src
    assert "collectionToolbar({label:'Schedule',key:'schedule',folds:true,period:[nav]," in app_src
    assert 'calendarLayout:phone&&' in app_src
    assert "onWholeUse(bar,'.planner-bar','.add-session',loadWhole)" in app_src

    # Insights shares one publicationSource scope control across Fairness, Workload, and Exports.
    insights_tab = app_src[app_src.index('insights:t=>pageTabs('):app_src.index('rules:async t=>{')]
    workload_block = app_src[app_src.index('async function workloadPage('):app_src.index('async function exportsPage(')]
    exports_block = app_src[app_src.index('async function exportsPage('):app_src.index('/** Subscribe once:')]
    assert "publicationSource(null,'Fairness','')" in insights_tab
    assert 'scopeControl:scoped?.control' in insights_tab
    assert 'syncInsightsScopeControl()' in insights_tab
    assert "publicationSource(target,'Scheduled workload'," in workload_block
    assert "publicationSource(target,'Exports'," in exports_block
