"""Compiled client and CSS contract tests verifying Insights Workload and Fairness place their shared collection
toolbar outside cards in the shared Insights stack with consistent tool order, scope controls, and saved-view
behavior."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from tests.test_client_empty_picker_next_steps import PICKER_DOM
from tests.test_client_phone_saved_view_toolbar import _collect_rules

ROOT = Path(__file__).resolve().parents[1]
WEB_SRC = ROOT / 'apps/web/src'
APP_CSS_PATH = ROOT / 'apps/web/public/assets/app.css'


def _run_node(client_modules: Path, script_body: str) -> dict:
    script = (
        PICKER_DOM
        + r"""
globalThis.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
globalThis.window.matchMedia = globalThis.matchMedia;
globalThis.requestAnimationFrame = fn => setTimeout(fn, 0);
globalThis.MutationObserver = class { observe() {} disconnect() {} };
globalThis.location = { hash: '#insights/workload', search: '', pathname: '/' };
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
    if (part === '.panel') return this.classList.contains('panel');
    if (part === '.fx-page') return this.classList.contains('fx-page');
    if (part === '.dt-toolbar') return this.classList.contains('dt-toolbar');
    if (part === '.dt-saved') return this.classList.contains('dt-saved');
    if (part === '.dt-tool') return this.classList.contains('dt-tool');
    if (part === '.dt-search-wrap') return this.classList.contains('dt-search-wrap');
    if (part === '.dt-body') return this.classList.contains('dt-body');
    if (part === '.dt-pager') return this.classList.contains('dt-pager');
    if (part === '.panel-head') return this.classList.contains('panel-head');
    if (part === '.wk-nav') return this.classList.contains('wk-nav');
    if (part === '.field') return this.classList.contains('field');
    if (part === '[data-table="workload"]') return this.attrs['data-table'] === 'workload';
    if (part === '[role=menuitemradio]') return this.attrs.role === 'menuitemradio';
    if (part === '[role=menuitem]') return this.attrs.role === 'menuitem';
    if (part.startsWith('[role^=menuitem]')) return String(this.attrs.role || '').startsWith('menuitem');
    return baseMatches.call(this, part);
  });
};
"""
        + f"const MODULE_DIR = {json.dumps(str(client_modules))};\n"
        + "const { pathToFileURL } = await import('node:url');\n"
        + "const loadModule = file => import(pathToFileURL(MODULE_DIR + '/' + file).href);\n"
        + script_body
    )
    proc = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_fairness_and_workload_place_collection_toolbar_outside_cards_with_shared_order(client_modules):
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

const apiMod = await loadModule('api.js');
const domMod = await loadModule('dom.js');
const tableMod = await loadModule('table_view.js');
const fairnessMod = await loadModule('fairness.js');
apiMod.clearSessionState();
fairnessMod.resetFairness();
tableMod.clearTableViews();

const classifyToolbar = (bar) => {
  const order = [];
  for (const child of bar.children) {
    if (child.hidden) continue;
    if (child.classList.contains('dt-saved')) order.push('saved');
    else if (child.classList.contains('wk-nav') || child.classList.contains('field')) order.push('scope');
    else if (child.classList.contains('dt-search-wrap')) order.push('search');
    else if (child.classList.contains('dt-tool')) {
      const label = (child.querySelector('.dt-tool-label')?.textContent || child.attrs['aria-label'] || '').split(':')[0].trim();
      order.push(label.toLowerCase());
    }
  }
  return {
    insidePanel: Boolean(bar.closest('.panel')),
    insideInsightsStack: Boolean(bar.closest('.fx-page')),
    role: bar.attrs.role || '',
    order,
    savedLabel: bar.querySelector('.dt-saved .dt-tool-label')?.textContent?.trim() || '',
    hidden: Boolean(bar.hidden),
  };
};

// 1. Fairness tab rendered through fairnessPage()
const fairnessHost = document.createElement('div');
document.body.append(fairnessHost);
const pageCtx = {
  me: { organisation: { timezone: 'UTC', week_start: 6 }, department: { name: 'Department' }, role: 'coordinator' },
  catalogues: {
    people: [{ id: 'p1', display_name: 'Staff 01' }, { id: 'p2', display_name: 'Staff 02' }],
    assignment_types: [], services: [], locations: [],
    categories: [{ id: 'cat-1', name: 'Rank A' }, { id: 'cat-2', name: 'Rank B' }],
    capabilities: [], programmes: [], rotation_types: [], cohorts: [],
  },
  ready: async () => {}, refresh: async () => {}, navigate() {}, setWorkspace() {},
  permits: () => true,
};
await fairnessMod.fairnessPage(pageCtx, fairnessHost, {});
await settle();

const fairnessStack = fairnessHost.querySelector('.fx-page');
const fairnessBar = fairnessStack?.querySelector('.dt-toolbar');
const fairnessPanel = fairnessStack?.querySelector('.panel');
const fairnessBefore = classifyToolbar(fairnessBar);

// Open Fairness Saved views and pick Grouped by rank
fairnessBar.querySelector('.dt-saved').click();
await settle();
const fairnessMenu = document.body.querySelector('.dt-saved-menu');
const fairnessRankItem = (fairnessMenu?.all() || []).find(
  n => n.attrs.role === 'menuitemradio' && n.textContent.includes('Grouped by rank')
);
fairnessRankItem?.click();
await settle();
const fairnessAfter = classifyToolbar(fairnessStack.querySelector('.dt-toolbar'));

// 2. Workload tab rendered through insightsStack() + dataTable({ id: 'workload', panel: head, ... })
const workloadHost = document.createElement('div');
document.body.append(workloadHost);
const grouping = domMod.select(
  'Report breakdown',
  [{ value: '', label: 'Whole publication' }, { value: 'week', label: 'Weekly' }, { value: 'month', label: 'Monthly' }],
  '',
  false,
);
const head = domMod.el(
  'div',
  { class: 'panel-head' },
  domMod.el('h2', { class: 'panel-title' }, 'Scheduled workload'),
  domMod.badge('Superseded', 'warn'),
);
const workloadRows = [
  { _key: '0', person_id: 'p1', display_name: 'Staff 01', rank: 'Rank A', assignments: 3, scheduled_hours: 12, planned_overtime_assignments: 1, planned_overtime_hours: 4, overtime_offered_hours: 4 },
  { _key: '1', person_id: 'p2', display_name: 'Staff 02', rank: 'Rank B', assignments: 2, scheduled_hours: 8, planned_overtime_assignments: 0, planned_overtime_hours: 0, overtime_offered_hours: 0 },
];
const workloadTable = tableMod.dataTable({
  id: 'workload',
  noun: ['person', 'people'],
  panel: head,
  rows: workloadRows,
  rowId: r => r._key,
  searchLabel: 'Search workload',
  searchPlaceholder: 'Person',
  controls: [grouping.wrap],
  defaults: { sort: ['hours', 'desc'], hidden: ['rank'] },
  presets: [
    { label: 'Grouped by rank', definition: { group: 'rank', sort: ['hours', 'desc'] } },
    {
      label: 'Overtime and extra duties',
      definition: { sort: ['ot', 'desc'] },
      where: r => Number(r.planned_overtime_assignments) > 0 || Number(r.overtime_offered_hours) > 0,
    },
  ],
  empty: ['Nobody in this version', fairnessMod.workloadEmptyLine(true)],
  columns: [
    { key: 'person', label: 'Person', text: r => r.display_name, cell: r => r.display_name },
    { key: 'rank', label: 'Rank', text: r => r.rank, facet: r => [r.rank], cell: r => r.rank },
    { key: 'assignments', label: 'Duties', num: true, sort: r => r.assignments, cell: r => String(r.assignments) },
    { key: 'hours', label: 'Scheduled hours', num: true, sort: r => r.scheduled_hours, cell: r => String(r.scheduled_hours) },
    { key: 'ot', label: 'Overtime duties', num: true, sort: r => r.planned_overtime_assignments, cell: r => String(r.planned_overtime_assignments) },
  ],
});
const workloadStack = fairnessMod.insightsStack(workloadTable.root);
workloadHost.append(workloadStack);
await settle();

const workloadRoot = workloadStack.querySelector('[data-table="workload"]');
const workloadBar = workloadRoot.querySelector('.dt-toolbar');
const workloadPanel = workloadRoot.querySelector('.panel');
const workloadBefore = classifyToolbar(workloadBar);
const workloadDirectChildren = workloadRoot.children.map(c => c.tagName.toLowerCase() + '.' + c.className.split(/\s+/).filter(Boolean).join('.'));
const workloadPanelChildren = workloadPanel.children.map(c => c.className.split(/\s+/).filter(Boolean)[0] || c.tagName.toLowerCase());
const viewSettingsInsideTableRoot = (workloadRoot.querySelectorAll('.dt-tool') || []).some(
  n => String(n.attrs['aria-label'] || '').startsWith('View settings')
);

// Switch Workload saved-view preset and verify toolbar stays outside .panel
workloadBar.querySelector('.dt-saved').click();
await settle();
const workloadMenu = document.body.querySelector('.dt-saved-menu');
const workloadPresetNames = (workloadMenu?.all() || [])
  .filter(n => n.attrs.role === 'menuitemradio')
  .map(n => n.textContent.trim());
const workloadOtItem = (workloadMenu?.all() || []).find(
  n => n.attrs.role === 'menuitemradio' && n.textContent.includes('Overtime and extra duties')
);
workloadOtItem?.click();
await settle();
const workloadAfter = classifyToolbar(workloadRoot.querySelector('.dt-toolbar'));
const workloadRowsAfterPreset = workloadPanel.querySelectorAll('tbody tr[data-row]').length;

// 3. Empty-rows Workload table still keeps toolbar outside .panel with Report breakdown intact
const emptyGrouping = domMod.select('Report breakdown', [{ value: '', label: 'Whole publication' }], '', false);
const emptyWorkload = tableMod.dataTable({
  id: 'workload-empty',
  noun: ['person', 'people'],
  panel: domMod.el('div', { class: 'panel-head' }, domMod.el('h2', { class: 'panel-title' }, 'Scheduled workload')),
  rows: [],
  rowId: r => r._key,
  controls: [emptyGrouping.wrap],
  empty: ['Nobody in this version', fairnessMod.workloadEmptyLine(true)],
  columns: [{ key: 'person', label: 'Person', text: r => r.display_name, cell: r => r.display_name }],
});
const emptyStack = fairnessMod.insightsStack(emptyWorkload.root);
const emptyBar = emptyStack.querySelector('.dt-toolbar');
const emptyPanel = emptyStack.querySelector('.panel');

// 4. Plain dataTable (without panel option) preserves direct-child .dt-body structure
const plainTable = tableMod.dataTable({
  id: 'plain-list',
  noun: ['item', 'items'],
  rows: [{ id: '1', name: 'Row 1' }],
  rowId: r => r.id,
  columns: [{ key: 'name', label: 'Name', text: r => r.name, cell: r => r.name }],
});
const plainHasPanel = Boolean(plainTable.root.querySelector('.panel'));
const plainDirectBody = plainTable.root.children.some(c => c.classList.contains('dt-body'));

console.log(JSON.stringify({
  fairnessHasPanel: Boolean(fairnessPanel),
  fairnessBefore,
  fairnessAfter,
  workloadBefore,
  workloadAfter,
  workloadDirectChildren,
  workloadPanelChildren,
  viewSettingsInsideTableRoot,
  workloadHasSupersededBadge: workloadPanel.querySelector('.panel-head .badge')?.textContent?.trim() || '',
  workloadHasBreakdownSelect: Boolean(workloadBar.querySelector('select')),
  workloadPresetNames,
  workloadRowsAfterPreset,
  emptyBarInsidePanel: Boolean(emptyBar.closest('.panel')),
  emptyBarHidden: Boolean(emptyBar.hidden),
  emptyPanelHasEmptyState: Boolean(emptyPanel.querySelector('.empty-state')),
  plainHasPanel,
  plainDirectBody,
}));
process.exit(0);
""")

    # Fairness: toolbar outside .panel inside .fx-page, shared tool order, saved-view switching intact
    assert got['fairnessHasPanel'] is True
    assert got['fairnessBefore']['insidePanel'] is False
    assert got['fairnessBefore']['insideInsightsStack'] is True
    assert got['fairnessBefore']['order'][0] == 'saved'
    assert got['fairnessBefore']['order'][1:4] == ['scope', 'scope', 'scope']
    assert got['fairnessBefore']['order'][4:] == ['search', 'filter', 'group', 'sort', 'view settings']
    assert got['fairnessBefore']['savedLabel'] == 'Default view'
    assert got['fairnessAfter']['savedLabel'] == 'Grouped by rank'
    assert got['fairnessAfter']['insidePanel'] is False

    # Workload: toolbar outside .panel inside .fx-page, exact shared tool order, panel-head + body inside .panel
    assert got['workloadBefore']['insidePanel'] is False
    assert got['workloadBefore']['insideInsightsStack'] is True
    assert got['workloadBefore']['order'] == ['saved', 'scope', 'search', 'filter', 'group', 'sort', 'view settings']
    assert got['workloadBefore']['savedLabel'] == 'Default view'
    assert got['workloadDirectChildren'][0].startswith('div.dt-toolbar')
    assert got['workloadDirectChildren'][1] == 'section.panel'
    assert got['workloadPanelChildren'][0] == 'panel-head'
    assert 'dt-body' in got['workloadPanelChildren']
    assert 'dt-pager' in got['workloadPanelChildren']
    assert got['viewSettingsInsideTableRoot'] is True
    assert got['workloadHasSupersededBadge'] == 'Superseded'
    assert got['workloadHasBreakdownSelect'] is True
    assert got['workloadPresetNames'] == ['Default view', 'Grouped by rank', 'Overtime and extra duties']
    assert got['workloadAfter']['savedLabel'] == 'Overtime and extra duties'
    assert got['workloadAfter']['insidePanel'] is False
    assert got['workloadRowsAfterPreset'] == 1

    # Empty Workload still keeps toolbar visible outside .panel
    assert got['emptyBarInsidePanel'] is False
    assert got['emptyBarHidden'] is False
    assert got['emptyPanelHasEmptyState'] is True

    # Non-carded dataTable remains unchanged
    assert got['plainHasPanel'] is False
    assert got['plainDirectBody'] is True


def test_app_and_css_wire_consistent_outside_card_toolbar_across_insights():
    app_src = (WEB_SRC / 'app.ts').read_text(encoding='utf-8')
    workload_block = app_src[app_src.index('async function workloadPage('):app_src.index('async function exportsPage(')]

    # Workload uses the shared Insights stack and dataTable panel option rather than nesting dataTable inside a panel.
    assert 'insightsStack(' in workload_block
    assert 'panel:head' in workload_block
    assert "dataTable<Row>({id:'workload'," in workload_block
    assert "el('section',{class:'panel'},el('div',{class:'panel-head'}" not in workload_block
    # Shared publicationSource / period alignment and Report breakdown remain intact.
    assert 'publicationSource(target,' in workload_block
    assert 'breakdownSelect()' in workload_block
    assert 'defaultInsightsPublication(' in workload_block

    # CSS keeps shared outside-card spacing and print suppression inside @layer screens.
    css = APP_CSS_PATH.read_text(encoding='utf-8') + '\n' + (APP_CSS_PATH.parent / 'fairness.css').read_text(encoding='utf-8')
    rules = _collect_rules(css)
    screen_rules = {(sel, ats): decls for layer, ats, sel, decls in rules if layer == 'screens'}
    assert screen_rules.get(('.fx-page>.dt', ()), {}).get('gap') == 'var(--fx-gap)'
    assert screen_rules.get(('.fx-page>.dt>.dt-toolbar', ()), {}).get('margin-bottom') == '0'
    assert screen_rules.get(('.dt>.panel', ()), {}).get('display') == 'flex'
    assert screen_rules.get(('.dt>.panel', ()), {}).get('flex-direction') == 'column'
    assert screen_rules.get(('.dt>.panel', ()), {}).get('gap') == 'var(--space-2)'
    assert screen_rules.get(('.dt>.panel>.panel-head', ()), {}).get('margin-bottom') == 'var(--space-0-5)'
    print_hidden = [
        sel for layer, ats, sel, decls in rules
        if layer == 'screens' and '@mediaprint' in ats and decls.get('display') == 'none'
    ]
    assert '.fx-toolbar' in print_hidden and '.fx-page>.dt>.dt-toolbar' in print_hidden
