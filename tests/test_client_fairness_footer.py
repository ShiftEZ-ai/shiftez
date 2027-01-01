"""Compiled-client tests for Insights > Fairness footer status across all roles and embedded wishesPanel isolation
(issue 567 / D-110).

Covers:
1. fairnessFooterText helper: consistent Fairness screen status across roles, singular/plural balance goals,
   Schedule score only for planners when scored (including score 0), empty when no published rota is in view.
2. Coordinator/planner Fairness footer lifecycle: scored rota, unscored rota, duplicate goal deduplication,
   empty period, unpublished department, invalid custom date range, all-sections-hidden, and failed goals read.
3. Staff Fairness footer lifecycle: Fairness owns a lifted .footer-status showing only staff-visible balance goal
   counts (never Schedule score, even if an unexpected schedule payload appeared), clearing on unpublished state.
4. Auditor and programme lead Fairness + embedded wishesPanel: Fairness owns .app-footer .page-status across
   scored, unscored, and unpublished states; embedded wishesPanel never prepends or replaces the Fairness footer
   with "0 wishes" / "N wishes"; the wishes panel still renders below Fairness with its own inline toolbar count
   and survives month/person redraws without touching the page footer.
5. Insights tab switching (Fairness + wishesPanel -> Workload -> Exports -> Fairness) and standalone wishesPanel
   opt-in ({liftFooter: true}) vs default embedded isolation.
"""
from __future__ import annotations

import json
import subprocess

from tests.test_client_collection_scroll_paging import COLLECTION_DOM

FAIRNESS_FOOTER_DOM = COLLECTION_DOM + r"""
Object.defineProperty(N.prototype, 'firstElementChild', {
  get() { return this.children[0] || null; },
  configurable: true,
});
Object.defineProperty(N.prototype, 'lastElementChild', {
  get() { const c = this.children; return c[c.length - 1] || null; },
  configurable: true,
});
const _ffMatches = N.prototype.matches;
N.prototype.matches = function (sel) {
  const parts = String(sel).split(',').map(s => s.trim()).filter(Boolean);
  if (parts.length > 1) return parts.some(p => this.matches(p));
  const s = parts[0] || '';
  const attrOnly = s.match(/^\[([a-zA-Z0-9_-]+)\]$/);
  if (attrOnly) return attrOnly[1] in this.attrs;
  return _ffMatches.call(this, s);
};
globalThis.location = {hash: '#insights/fairness', search: '', pathname: '/'};
"""


def _run_node(script: str) -> dict:
    proc = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_fairness_footer_text_helper_is_consistent_and_respects_role_visibility(client_modules):
    fairness_url = json.dumps((client_modules / 'fairness.js').as_uri())
    got = _run_node(FAIRNESS_FOOTER_DOM + f"""
const {{fairnessFooterText}} = await import({fairness_url});
const ws = {{id: 'w-1', name: 'October rota', starts_on: '2026-10-01', ends_on: '2026-11-01', status: 'published'}};
console.log(JSON.stringify({{
  plannerScoredTwo: fairnessFooterText({{planner: true, workspace: ws, schedule: {{score: 84.5}}, goalsCount: 2}}),
  plannerScoredOne: fairnessFooterText({{planner: true, workspace: ws, schedule: {{score: 91}}, goalsCount: 1}}),
  plannerScoredZero: fairnessFooterText({{planner: true, workspace: ws, schedule: {{score: 0}}, goalsCount: 0}}),
  plannerNullScore: fairnessFooterText({{planner: true, workspace: ws, schedule: {{score: null}}, goalsCount: 2}}),
  plannerUnscored: fairnessFooterText({{planner: true, workspace: ws, schedule: null, goalsCount: 2}}),
  plannerUnscoredZero: fairnessFooterText({{planner: true, workspace: ws, schedule: null, goalsCount: 0}}),
  staffTwo: fairnessFooterText({{planner: false, workspace: ws, schedule: null, goalsCount: 2}}),
  staffOne: fairnessFooterText({{planner: false, workspace: ws, schedule: null, goalsCount: 1}}),
  staffZero: fairnessFooterText({{planner: false, workspace: ws, schedule: null, goalsCount: 0}}),
  staffNeverLeaksScore: fairnessFooterText({{planner: false, workspace: ws, schedule: {{score: 88}}, goalsCount: 1}}),
  noWorkspacePlanner: fairnessFooterText({{planner: true, workspace: null, schedule: {{score: 84}}, goalsCount: 2}}),
  noWorkspaceStaff: fairnessFooterText({{planner: false, workspace: null, schedule: null, goalsCount: 0}}),
}}));
process.exit(0);
""")
    assert got == {
        'plannerScoredTwo': 'Schedule score 84.5 / 100 · 2 balance goals',
        'plannerScoredOne': 'Schedule score 91 / 100 · 1 balance goal',
        'plannerScoredZero': 'Schedule score 0 / 100 · 0 balance goals',
        'plannerNullScore': '2 balance goals',
        'plannerUnscored': '2 balance goals',
        'plannerUnscoredZero': '0 balance goals',
        'staffTwo': '2 balance goals',
        'staffOne': '1 balance goal',
        'staffZero': '0 balance goals',
        'staffNeverLeaksScore': '1 balance goal',
        'noWorkspacePlanner': '',
        'noWorkspaceStaff': '',
    }


def test_fairness_footer_status_across_planner_and_staff_states(client_modules):
    api_url = json.dumps((client_modules / 'api.js').as_uri())
    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    fairness_url = json.dumps((client_modules / 'fairness.js').as_uri())
    got = _run_node(FAIRNESS_FOOTER_DOM + f"""
const api = await import({api_url});
const dom = await import({dom_url});
const fx = await import({fairness_url});
const {{el, liftFooterStatus, CAPABILITY}} = dom;
const {{pageStatus}} = _installFooterShell();
const main = el('main', {{id: 'main'}});
document.body.append(main);

const ws = {{id: 'w-1', name: 'October rota', starts_on: '2026-10-01', ends_on: '2026-11-01', status: 'published'}};
const goalA = {{
  goal_id: 'g-1', name: 'Fair duties', metric: 'duties', unit: 'duties', strength: 'medium',
  score: 88, trend: [], people: [{{person_id: 'p1', name: 'Staff 01', actual: 3, expected: 3, status: 'within'}}], pairs: [],
}};
// Exact duplicate of goalA that goalsSection deduplicates into one card; footer count must match visible cards.
const goalADup = {{...goalA}};
const goalB = {{
  goal_id: 'g-2', name: 'Weekend balance', metric: 'weekends', unit: 'weekends', strength: 'high',
  score: 72, trend: [], people: [{{person_id: 'p1', name: 'Staff 01', actual: 1, expected: 1, status: 'within'}}], pairs: [],
}};
const emptyDist = {{metric: 'duties', unit: 'duties', basis: 'reference', share_by: 'available_days', people: []}};
const emptyExp = {{rows: [], cols: [], cells: []}};

let mode = 'scored';
globalThis.fetch = async path => {{
  const u = String(path);
  if (u.startsWith('/api/table-views')) return json({{views: []}});
  if (u.startsWith('/api/home/rotas')) return json({{workspaces: mode === 'unpublished' ? [] : [ws]}});
  if (u.startsWith('/api/fairness/goals')) {{
    if (mode === 'error') return new Response(JSON.stringify({{detail: 'Server error'}}), {{status: 500, headers: {{'content-type': 'application/json'}}}});
    if (mode === 'unpublished') return json({{workspace: null, schedule: null, score_trend: [], goals: []}});
    if (mode === 'empty_period') {{
      if (u === '/api/fairness/goals') return json({{workspace: ws, schedule: null, score_trend: [], goals: []}});
      return json({{workspace: null, schedule: null, score_trend: [], goals: []}});
    }}
    if (mode === 'unscored') return json({{workspace: ws, schedule: null, score_trend: [], goals: [goalA, goalADup, goalB]}});
    if (mode === 'staff') return json({{workspace: ws, schedule: null, score_trend: [], goals: [goalA]}});
    if (mode === 'staff_leaked_score') return json({{workspace: ws, schedule: {{score: 95, publishable: true, components: {{}}, why: []}}, score_trend: [], goals: [goalA]}});
    return json({{workspace: ws, schedule: {{score: 84, publishable: true, components: {{}}, why: []}}, score_trend: [], goals: [goalA, goalADup, goalB]}});
  }}
  if (u.startsWith('/api/fairness/distribution')) return json(emptyDist);
  if (u.startsWith('/api/fairness/exposure')) return json(emptyExp);
  return json({{}});
}};

const makeCtx = role => ({{
  me: {{identity_id: 'u-' + role, person_id: 'p1', organisation: {{timezone: 'UTC', week_start: 6}}, department: {{name: 'Dept'}}, roles: [role]}},
  catalogues: {{
    people: [{{id: 'p1', display_name: 'Staff 01'}}],
    assignment_types: [], services: [], locations: [], categories: [], capabilities: [], programmes: [], rotation_types: [], cohorts: [],
  }},
  ready: async () => {{}}, refresh: async () => {{}}, navigate() {{}}, setWorkspace() {{}},
  permits: (...caps) => role === 'coordinator' ? caps.includes(CAPABILITY.COORDINATOR) : caps.includes(CAPABILITY.STAFF),
}});

const mount = async (role, nextMode) => {{
  mode = nextMode;
  api.clearSessionState();
  fx.resetFairness();
  const pane = el('div');
  main.replaceChildren(pane);
  await fx.fairnessPage(makeCtx(role), pane, {{}});
  liftFooterStatus(main);
  await settle();
  return {{
    pane,
    footerNodes: pageStatus.querySelectorAll('.footer-status').length,
    footerText: pageStatus.textContent.trim(),
    goalCards: pane.querySelectorAll('.fx-goal').length,
  }};
}};

const coordScored = await mount('coordinator', 'scored');
const coordUnscored = await mount('coordinator', 'unscored');
const coordEmptyPeriod = await mount('coordinator', 'empty_period');
const coordUnpublished = await mount('coordinator', 'unpublished');
const coordError = await mount('coordinator', 'error');

// Reload coordinator scored, then enter invalid custom date range: footer must clear.
const coordBeforeInvalid = await mount('coordinator', 'scored');
const periodSel = coordBeforeInvalid.pane.querySelectorAll('select').find(s => s.querySelectorAll('option').some(o => o.value === 'custom'));
periodSel.value = 'custom';
periodSel.dispatchEvent(new Event('change', {{bubbles: true}}));
await settle();
const dateInputs = coordBeforeInvalid.pane.querySelectorAll('input').filter(i => i.classList.contains('date-text'));
dateInputs[0].value = '2026-10-20';
dateInputs[1].value = '2026-10-10';
dateInputs[1].dispatchEvent(new Event('blur'));
await settle();
const coordInvalidDatesFooter = pageStatus.textContent.trim();

// Staff: Fairness owns lifted .footer-status, never shows Schedule score, clears when unpublished.
const staffLoaded = await mount('staff', 'staff');
const staffLeakedGuard = await mount('staff', 'staff_leaked_score');
const staffUnpublished = await mount('staff', 'unpublished');

console.log(JSON.stringify({{
  coordScored: {{footerNodes: coordScored.footerNodes, footerText: coordScored.footerText, goalCards: coordScored.goalCards}},
  coordUnscored: {{footerNodes: coordUnscored.footerNodes, footerText: coordUnscored.footerText, goalCards: coordUnscored.goalCards}},
  coordEmptyPeriod: {{footerNodes: coordEmptyPeriod.footerNodes, footerText: coordEmptyPeriod.footerText}},
  coordUnpublished: {{footerNodes: coordUnpublished.footerNodes, footerText: coordUnpublished.footerText}},
  coordError: {{footerNodes: coordError.footerNodes, footerText: coordError.footerText}},
  coordInvalidDatesFooter,
  staffLoaded: {{footerNodes: staffLoaded.footerNodes, footerText: staffLoaded.footerText, goalCards: staffLoaded.goalCards}},
  staffLeakedGuard: {{footerNodes: staffLeakedGuard.footerNodes, footerText: staffLeakedGuard.footerText}},
  staffUnpublished: {{footerNodes: staffUnpublished.footerNodes, footerText: staffUnpublished.footerText}},
  failures,
}}));
process.exit(0);
""")
    assert got['failures'] == [], got
    assert got['coordScored'] == {'footerNodes': 1, 'footerText': 'Schedule score 84 / 100 · 2 balance goals', 'goalCards': 2}
    assert got['coordUnscored'] == {'footerNodes': 1, 'footerText': '2 balance goals', 'goalCards': 2}
    assert got['coordEmptyPeriod'] == {'footerNodes': 1, 'footerText': ''}
    assert got['coordUnpublished'] == {'footerNodes': 1, 'footerText': ''}
    assert got['coordError'] == {'footerNodes': 1, 'footerText': ''}
    assert got['coordInvalidDatesFooter'] == ''
    assert got['staffLoaded'] == {'footerNodes': 1, 'footerText': '1 balance goal', 'goalCards': 1}
    assert got['staffLeakedGuard'] == {'footerNodes': 1, 'footerText': '1 balance goal'}
    assert 'Schedule score' not in got['staffLoaded']['footerText']
    assert 'Schedule score' not in got['staffLeakedGuard']['footerText']
    assert got['staffUnpublished'] == {'footerNodes': 1, 'footerText': ''}


def test_fairness_filtered_empty_row_is_removed_and_recreated_across_filter_changes(client_modules):
    api_url = json.dumps((client_modules / 'api.js').as_uri())
    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    fairness_url = json.dumps((client_modules / 'fairness.js').as_uri())
    got = _run_node(FAIRNESS_FOOTER_DOM + f"""
const api = await import({api_url});
const dom = await import({dom_url});
const fx = await import({fairness_url});
const {{el, CAPABILITY}} = dom;
const reply = body => new Response(JSON.stringify(body), {{status: 200, headers: {{'content-type': 'application/json'}}}});
const ws = {{id: 'w-1', name: 'October rota', starts_on: '2026-10-01', ends_on: '2026-11-01', status: 'published'}};
globalThis.fetch = async path => {{
  const u = String(path);
  if (u.startsWith('/api/table-views')) return reply({{views: []}});
  if (u.startsWith('/api/home/rotas')) return reply({{workspaces: [ws]}});
  if (u.startsWith('/api/fairness/goals')) return reply({{workspace: ws, schedule: null, score_trend: [], goals: []}});
  if (u.startsWith('/api/fairness/distribution')) return reply({{metric: 'duties', unit: 'duties', basis: 'reference', share_by: 'available_days', people: []}});
  if (u.startsWith('/api/fairness/exposure')) return reply({{rows: [], cols: [], cells: []}});
  return reply({{}});
}};
const pageCtx = {{
  me: {{identity_id: 'u-1', person_id: 'p1', organisation: {{timezone: 'UTC', week_start: 6}}, department: {{name: 'Dept'}}, roles: ['coordinator']}},
  catalogues: {{people: [{{id: 'p1', display_name: 'Staff 01'}}], assignment_types: [], services: [{{id: 's1', name: 'Clinic Alpha'}}], locations: [], categories: [], capabilities: [], programmes: [], rotation_types: [], cohorts: []}},
  ready: async () => {{}}, refresh: async () => {{}}, navigate() {{}}, setWorkspace() {{}},
  permits: (...caps) => caps.includes(CAPABILITY.COORDINATOR),
}};
const pane = el('div');
document.body.append(pane);
const wait = async () => {{ for (let i = 0; i < 20; i++) await new Promise(r => setImmediate(r)); }};
const filteredEmpty = () => pane.querySelectorAll('.fx-filtered-empty').length;
await fx.fairnessPage(pageCtx, pane, {{}});
await wait();
const initial = filteredEmpty();
const filterButton = () => [...pane.querySelectorAll('.dt-tool')].find(b => (b.getAttribute('aria-label') || '').startsWith('Filter'));
const chooseClinic = () => {{
  let panel = document.querySelector('.popover[aria-label="Filter"]');
  if (!panel) {{ filterButton().click(); panel = document.querySelector('.popover[aria-label="Filter"]'); }}
  const clinic = [...panel.querySelectorAll('.pick-button')].find(b => (b.getAttribute('aria-label') || '').startsWith('Clinics:'));
  clinic.click();
  [...document.querySelectorAll('.picker-row')].find(r => r.textContent.trim() === 'Clinic Alpha').click();
}};
chooseClinic();
await wait();
const filtered = filteredEmpty();
document.querySelector('.popover[aria-label="Filter"] .dt-clear').click();
await wait();
const cleared = filteredEmpty();
chooseClinic();
await wait();
const filteredAgain = filteredEmpty();
console.log(JSON.stringify({{initial, filtered, cleared, filteredAgain}}));
process.exit(0);
""")
    assert got == {'initial': 0, 'filtered': 1, 'cleared': 0, 'filteredAgain': 1}


def test_embedded_wishes_panel_never_replaces_fairness_footer_for_auditor_and_programme_lead(client_modules):
    api_url = json.dumps((client_modules / 'api.js').as_uri())
    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    fairness_url = json.dumps((client_modules / 'fairness.js').as_uri())
    wishes_url = json.dumps((client_modules / 'wishes.js').as_uri())
    table_url = json.dumps((client_modules / 'table_view.js').as_uri())
    got = _run_node(FAIRNESS_FOOTER_DOM + f"""
const api = await import({api_url});
const dom = await import({dom_url});
const fx = await import({fairness_url});
const {{wishesPanel}} = await import({wishes_url});
const {{dataTable, clearTableViews}} = await import({table_url});
const {{el, liftFooterStatus, CAPABILITY}} = dom;
const {{pageStatus}} = _installFooterShell();
const main = el('main', {{id: 'main'}});
document.body.append(main);

const ws = {{id: 'w-1', name: 'October rota', starts_on: '2026-10-01', ends_on: '2026-11-01', status: 'published'}};
const goalA = {{
  goal_id: 'g-1', name: 'Fair duties', metric: 'duties', unit: 'duties', strength: 'medium',
  score: 88, trend: [], people: [{{person_id: 'p1', name: 'Staff 01', actual: 3, expected: 3, status: 'within'}}], pairs: [],
}};
const wishRow = (id, day) => ({{
  id, revision: 1, person_id: 'p1', kind: 'prefer_off', first_day: day, last_day: day, points: 1,
  note: 'Rest day', outcome: null, locked: false, repeat: null,
}});

let goalsMode = 'scored';
let wishesReply = [];
globalThis.fetch = async path => {{
  const u = String(path);
  if (u.startsWith('/api/table-views')) return json({{views: []}});
  if (u.startsWith('/api/home/rotas')) return json({{workspaces: goalsMode === 'unpublished' ? [] : [ws]}});
  if (u.startsWith('/api/fairness/goals')) {{
    if (goalsMode === 'unpublished') return json({{workspace: null, schedule: null, score_trend: [], goals: []}});
    if (goalsMode === 'unscored') return json({{workspace: ws, schedule: null, score_trend: [], goals: [goalA]}});
    return json({{workspace: ws, schedule: {{score: 84, publishable: true, components: {{}}, why: []}}, score_trend: [], goals: [goalA]}});
  }}
  if (u.startsWith('/api/fairness/distribution')) return json({{metric: 'duties', unit: 'duties', basis: 'reference', share_by: 'available_days', people: []}});
  if (u.startsWith('/api/fairness/exposure')) return json({{rows: [], cols: [], cells: []}});
  if (u.startsWith('/api/wishes')) return json({{
    wishes: wishesReply, budget_points: 5, period: 'month', week_start: 6, max_points: 3,
    usage: [{{start: '2026-10-01', end: '2026-11-01', used: wishesReply.length}}],
    multipliers: {{}}, duty_types: [], type_settings: {{}}, settled: [],
  }});
  return json({{}});
}};

const makeCtx = role => ({{
  me: {{identity_id: 'u-' + role, person_id: null, organisation: {{timezone: 'UTC', week_start: 6}}, department: {{name: 'Dept'}}, roles: [role]}},
  catalogues: {{
    people: [{{id: 'p1', display_name: 'Staff 01'}}],
    assignment_types: [], services: [], locations: [], categories: [], capabilities: [], programmes: [], rotation_types: [], cohorts: [],
  }},
  ready: async () => {{}}, refresh: async () => {{}}, navigate() {{}}, setWorkspace() {{}},
  permits: (...caps) => role === 'auditor' ? caps.includes(CAPABILITY.AUDITOR) : caps.includes(CAPABILITY.PROGRAMME_LEAD),
}});

const mountFairnessWithWishes = async (role, mode, wishes) => {{
  goalsMode = mode;
  wishesReply = wishes;
  api.clearSessionState();
  fx.resetFairness();
  clearTableViews();
  const pane = el('div');
  main.replaceChildren(pane);
  const pageCtx = makeCtx(role);
  await fx.fairnessPage(pageCtx, pane, {{}});
  pane.append(await wishesPanel(pageCtx));
  liftFooterStatus(main);
  await settle();
  const wishesSection = pane.querySelector('section.wishes');
  return {{
    pane,
    wishesSection,
    footerText: pageStatus.textContent.trim(),
    footerCountNodes: pageStatus.querySelectorAll('.dt-count').length,
    footerStatusNodes: pageStatus.querySelectorAll('.footer-status').length,
    wishesRendered: Boolean(wishesSection),
    wishesHasNoLiftAttr: wishesSection?.hasAttribute('data-no-footer-lift') ?? false,
    wishesInlineCount: wishesSection?.querySelector('.dt-count')?.textContent?.trim() || '',
    wishesHasEmptyState: Boolean(wishesSection?.querySelector('.empty-state')),
  }};
}};

// 1. Auditor: scored (with 0 wishes), unscored (with 2 wishes), unpublished (with 0 wishes)
const audScored = await mountFairnessWithWishes('auditor', 'scored', []);
const audUnscored = await mountFairnessWithWishes('auditor', 'unscored', [wishRow('w1', '2026-10-05'), wishRow('w2', '2026-10-12')]);
const audUnpublished = await mountFairnessWithWishes('auditor', 'unpublished', []);

// 2. Programme lead: scored (with 0 wishes) + interact with wishesPanel Next month (footer must stay untouched)
const plScored = await mountFairnessWithWishes('programme_lead', 'scored', []);
wishesReply = [wishRow('w3', '2026-11-03')];
const nextBtn = plScored.wishesSection.querySelectorAll('button').find(b => b.getAttribute('aria-label') === 'Next month');
nextBtn.click();
await settle();
const plAfterWishesRedraw = {{
  footerText: pageStatus.textContent.trim(),
  footerCountNodes: pageStatus.querySelectorAll('.dt-count').length,
  wishesInlineCount: plScored.wishesSection.querySelector('.dt-count')?.textContent?.trim() || '',
}};

// 3. Insights tab switch round-trip: Fairness+wishes -> Workload (lifts people count) -> Exports (empty) -> Fairness+wishes
const workloadPane = el('div', {{}}, dataTable({{
  id: 'workload-tab-check',
  noun: ['person', 'people'],
  rows: [{{id: 'p1', name: 'Staff 01'}}, {{id: 'p2', name: 'Staff 02'}}],
  rowId: r => r.id,
  columns: [{{key: 'name', label: 'Person', text: r => r.name, cell: r => r.name}}],
}}).root);
main.replaceChildren(workloadPane);
liftFooterStatus(main);
const workloadFooter = pageStatus.textContent.trim();

const exportsPane = el('div', {{}}, el('section', {{class: 'panel'}}, el('h2', {{}}, 'Downloads')));
main.replaceChildren(exportsPane);
liftFooterStatus(main);
const exportsFooter = pageStatus.textContent.trim();

const backToFairness = await mountFairnessWithWishes('auditor', 'scored', []);

// 4. Standalone wishesPanel opt-in ({{liftFooter: true}}) vs default embedded isolation
const standalonePane = el('div');
main.replaceChildren(standalonePane);
wishesReply = [wishRow('w4', '2026-10-08')];
standalonePane.append(await wishesPanel(makeCtx('auditor'), undefined, undefined, {{liftFooter: true}}));
liftFooterStatus(main);
const standaloneFooter = pageStatus.textContent.trim();
const standaloneInlineCounts = standalonePane.querySelectorAll('.dt-count').length;

const embeddedOnlyPane = el('div');
main.replaceChildren(embeddedOnlyPane);
embeddedOnlyPane.append(await wishesPanel(makeCtx('auditor')));
liftFooterStatus(main);
const embeddedOnlyFooter = pageStatus.textContent.trim();
const embeddedOnlyInlineCount = embeddedOnlyPane.querySelector('.dt-count')?.textContent?.trim() || '';

console.log(JSON.stringify({{
  audScored: {{
    footerText: audScored.footerText, footerCountNodes: audScored.footerCountNodes,
    footerStatusNodes: audScored.footerStatusNodes, wishesRendered: audScored.wishesRendered,
    wishesHasNoLiftAttr: audScored.wishesHasNoLiftAttr, wishesInlineCount: audScored.wishesInlineCount,
    wishesHasEmptyState: audScored.wishesHasEmptyState,
  }},
  audUnscored: {{
    footerText: audUnscored.footerText, footerCountNodes: audUnscored.footerCountNodes,
    wishesInlineCount: audUnscored.wishesInlineCount,
  }},
  audUnpublished: {{
    footerText: audUnpublished.footerText, footerCountNodes: audUnpublished.footerCountNodes,
    wishesInlineCount: audUnpublished.wishesInlineCount,
  }},
  plScored: {{
    footerText: plScored.footerText, footerCountNodes: plScored.footerCountNodes,
    wishesRendered: plScored.wishesRendered, wishesInlineCount: plScored.wishesInlineCount,
  }},
  plAfterWishesRedraw,
  workloadFooter,
  exportsFooter,
  backToFairnessFooter: backToFairness.footerText,
  standaloneFooter,
  standaloneInlineCounts,
  embeddedOnlyFooter,
  embeddedOnlyInlineCount,
  failures,
}}));
process.exit(0);
""")
    assert got['failures'] == [], got
    assert got['audScored'] == {
        'footerText': 'Schedule score 84 / 100 · 1 balance goal',
        'footerCountNodes': 0,
        'footerStatusNodes': 1,
        'wishesRendered': True,
        'wishesHasNoLiftAttr': True,
        'wishesInlineCount': '0 wishes',
        'wishesHasEmptyState': True,
    }
    assert got['audUnscored'] == {
        'footerText': '1 balance goal',
        'footerCountNodes': 0,
        'wishesInlineCount': '2 wishes',
    }
    assert got['audUnpublished'] == {
        'footerText': '',
        'footerCountNodes': 0,
        'wishesInlineCount': '0 wishes',
    }
    assert got['plScored'] == {
        'footerText': 'Schedule score 84 / 100 · 1 balance goal',
        'footerCountNodes': 0,
        'wishesRendered': True,
        'wishesInlineCount': '0 wishes',
    }
    assert got['plAfterWishesRedraw'] == {
        'footerText': 'Schedule score 84 / 100 · 1 balance goal',
        'footerCountNodes': 0,
        'wishesInlineCount': '1 wish',
    }
    assert got['workloadFooter'] == '2 people'
    assert got['exportsFooter'] == ''
    assert got['backToFairnessFooter'] == 'Schedule score 84 / 100 · 1 balance goal'
    assert got['standaloneFooter'] == '1 wish'
    assert got['standaloneInlineCounts'] == 0
    assert got['embeddedOnlyFooter'] == ''
    assert got['embeddedOnlyInlineCount'] == '1 wish'
