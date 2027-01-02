"""Compiled-client tests for Access & approvals read-only markers and active-collection footer counts
(issue 460 / D-185).

Covers:
1. reviewRoutesReadOnly & reviewRoutesFooterText contract helpers across every role (admin, coordinator,
   approver, programme_lead, auditor, dual roles) on desktop and phone, and every route state (empty,
   all-active, mixed, proposed-only, paged total).
2. Compiled routingPage() + liftHeader + liftFooterStatus across coordinator, auditor, approver,
   programme_lead, and admin (desktop and phone), with empty and populated routes and non-empty
   Self-approval permissions rows:
   - Explicit "View only" marker (viewOnlyBadge) appears on genuinely read-only views (coordinator and
     auditor on desktop/phone, programme_lead and admin-without-approver on phone) and is absent when
     the viewer holds write actions on that tab.
   - .app-footer .page-status always describes the active Review routes collection and never lifts or
     prepends the secondary Self-approval permissions table count ("0 permissions" / "2 permissions"),
     while Self-approval permissions keeps its own inline toolbar count.
3. Compiled accessPage() ('people' and 'history') + routingPage() ('routes') tab switching and search:
   - Admin switches People & roles -> Review routes -> Role history -> People & roles:
     - People & roles has no "View only" marker and lifts "3 people" (updating to "1 of 3 people" on search).
     - Review routes has no "View only" marker and lifts "0 review routes" (not "2 permissions").
     - Role history shows the explicit "View only" marker and lifts "4 grants" (updating to "2 of 4 grants"
       on search), never counting the off-screen People & roles table.
   - Operator and installation_admin on People & roles hold grant actions and show no "View only" marker.
   - A viewer without grantable roles on People & roles receives the explicit "View only" marker and no
     "Give a role" row action.
4. Shared dom.ts liftFooterStatus() + tabs() isolation: switching away from a tab whose panel owns a
   .footer-status restores that .footer-status into its hidden tabpanel so an off-screen tab never leaks
   into .app-footer .page-status, and switching back cleanly re-lifts it.
"""
from __future__ import annotations

import json
import subprocess

from tests.test_client_app_fragments import cut
from tests.test_client_collection_scroll_paging import COLLECTION_DOM

PERMISSIONS_DOM = COLLECTION_DOM + r"""
Object.defineProperty(N.prototype, 'firstElementChild', {
  get() { return this.children[0] || null; },
  configurable: true,
});
Object.defineProperty(N.prototype, 'lastElementChild', {
  get() { const c = this.children; return c[c.length - 1] || null; },
  configurable: true,
});
Object.defineProperty(N.prototype, 'rows', {
  get() { return this.querySelectorAll('tr'); },
  configurable: true,
});
Object.defineProperty(N.prototype, 'cells', {
  get() { return this.children.filter(c => c.tagName === 'TH' || c.tagName === 'TD'); },
  configurable: true,
});
Object.defineProperty(N.prototype, 'tHead', {
  get() { return this.children.find(c => c.tagName === 'THEAD') || null; },
  configurable: true,
});
const _origSetAttr = N.prototype.setAttribute;
N.prototype.setAttribute = function (k, v) {
  _origSetAttr.call(this, k, v);
  if (k.startsWith('data-')) {
    const prop = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
    this.dataset[prop] = String(v);
  }
};
const _origRmAttr = N.prototype.removeAttribute;
N.prototype.removeAttribute = function (k) {
  _origRmAttr.call(this, k);
  if (k.startsWith('data-')) {
    const prop = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
    delete this.dataset[prop];
  }
};
const _permMatches = N.prototype.matches;
N.prototype.matches = function (sel) {
  const parts = String(sel).split(',').map(s => s.trim()).filter(Boolean);
  if (parts.length > 1) return parts.some(p => this.matches(p));
  const s = parts[0] || '';
  const attrOnly = s.match(/^\[([a-zA-Z0-9_-]+)\]$/);
  if (attrOnly) return attrOnly[1] in this.attrs;
  const attrEq = /^([a-z0-9_-]*)\[([a-z0-9_-]+)="([^"]*)"\]$/i.exec(s);
  if (attrEq) {
    const [, tag, attr, val] = attrEq;
    if (tag && this.tagName !== tag.toUpperCase()) return false;
    return this.attrs[attr] === val;
  }
  return _permMatches.call(this, s);
};
document.createComment = text => new N('#comment', text);
N.prototype.before = function (...nodes) {
  const p = this.parentElement;
  if (!p) return;
  const idx = p.kids.indexOf(this);
  if (idx < 0) return;
  const flat = nodes.map(x => typeof x === 'string' ? new N('#text', x) : x).filter(Boolean);
  for (const n of flat) {
    n.remove();
    n.parentElement = p;
  }
  p.kids.splice(idx, 0, ...flat);
};
N.prototype.replaceWith = function (...nodes) {
  const p = this.parentElement;
  if (!p) return;
  const idx = p.kids.indexOf(this);
  if (idx < 0) return;
  this.parentElement = null;
  const flat = nodes.map(x => typeof x === 'string' ? new N('#text', x) : x).filter(Boolean);
  for (const n of flat) {
    n.remove();
    n.parentElement = p;
  }
  p.kids.splice(idx, 1, ...flat);
};
globalThis.location = {hash: '#access/routes', search: '', pathname: '/'};

function _installShell() {
  const {pageStatus} = _installFooterShell();
  const topbar = document.createElement('header');
  topbar.className = 'topbar';
  const pageTitle = document.createElement('div');
  pageTitle.className = 'department-title page-title';
  const h1 = document.createElement('h1');
  h1.textContent = 'Access & approvals';
  pageTitle.append(h1);
  const pageActions = document.createElement('div');
  pageActions.className = 'page-actions';
  topbar.append(pageTitle, pageActions);
  document.body.prepend(topbar);
  const liftHeader = content => {
    const head = content.firstElementChild;
    if (head && head.classList.contains('section-head')) {
      const actsBox = head.querySelector('.actions');
      const actions = actsBox ? [...actsBox.children].sort(
        (x, y) => Number(x.classList.contains('primary')) - Number(y.classList.contains('primary'))
      ) : [];
      pageActions.replaceChildren(...actions);
      head.remove();
    }
  };
  return {pageStatus, pageActions, liftHeader};
}
"""


def _run_node(script: str) -> dict:
    proc = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_review_routes_read_only_and_footer_text_helpers(client_modules):
    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    gov_url = json.dumps((client_modules / 'governance.js').as_uri())
    got = _run_node(PERMISSIONS_DOM + f"""
const {{hasAccess}} = await import({dom_url});
const {{reviewRoutesReadOnly, reviewRoutesFooterText}} = await import({gov_url});
const ctxFor = roles => ({{permits: (...caps) => caps.some(c => hasAccess(roles, c))}});
const roles = [
  ['coordinator', ['coordinator']],
  ['auditor', ['auditor']],
  ['approver', ['approver']],
  ['programme_lead', ['programme_lead']],
  ['admin', ['admin']],
  ['coord_approver', ['coordinator', 'approver']],
  ['admin_approver', ['admin', 'approver']],
];
const desktop = Object.fromEntries(roles.map(([k, r]) => [k, reviewRoutesReadOnly(ctxFor(r), false)]));
const phone = Object.fromEntries(roles.map(([k, r]) => [k, reviewRoutesReadOnly(ctxFor(r), true)]));
const active = {{id: 'r1', status: 'active'}};
const active2 = {{id: 'r2', status: 'active'}};
const proposed = {{id: 'r3', status: 'proposed'}};
console.log(JSON.stringify({{
  desktop,
  phone,
  footer: {{
    empty: reviewRoutesFooterText([], 0),
    oneActive: reviewRoutesFooterText([active], 1),
    twoActive: reviewRoutesFooterText([active, active2], 2),
    oneProposed: reviewRoutesFooterText([proposed], 1),
    mixed: reviewRoutesFooterText([active, proposed], 2),
    paged: reviewRoutesFooterText([active, proposed], 60),
  }},
}}));
process.exit(0);
""")
    assert got['desktop'] == {
        'coordinator': True,
        'auditor': True,
        'approver': False,
        'programme_lead': False,
        'admin': False,
        'coord_approver': False,
        'admin_approver': False,
    }
    assert got['phone'] == {
        'coordinator': True,
        'auditor': True,
        'approver': False,
        'programme_lead': True,
        'admin': True,
        'coord_approver': False,
        'admin_approver': False,
    }
    assert got['footer'] == {
        'empty': '0 review routes',
        'oneActive': '1 active review route',
        'twoActive': '2 active review routes',
        'oneProposed': '1 review route · Built-in independent approval in use',
        'mixed': '2 review routes · 1 active',
        'paged': '60 review routes',
    }


def test_review_routes_view_only_marker_and_footer_isolation_across_roles(client_modules):
    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    gov_url = json.dumps((client_modules / 'governance.js').as_uri())
    got = _run_node(PERMISSIONS_DOM + f"""
const dom = await import({dom_url});
const gov = await import({gov_url});
const {{el, hasAccess, liftFooterStatus}} = dom;
dom.setWeekStart(6, 'UTC');
const {{pageStatus, pageActions, liftHeader}} = _installShell();
const main = el('main', {{id: 'main'}});
document.body.append(main);

const proposedRoute = {{
  id: 'route-prop', revision: 1, name: 'Autumn route', status: 'proposed', purpose: 'rota',
  starts_on: '2026-10-01', ends_on: null, created_by: 'admin-other',
  definition: {{
    steps: [{{key: 's1', label: 'Clinical review', role: 'approver', approvals_required: 1, deadline_hours: 48}}],
    urgent_steps: null,
  }},
}};
const activeRoute = {{
  id: 'route-act', revision: 1, name: 'Standard route', status: 'active', purpose: 'rota',
  starts_on: '2026-09-01', ends_on: null, created_by: 'admin-other',
  definition: {{
    steps: [{{key: 's1', label: 'Clinical review', role: 'approver', approvals_required: 1, deadline_hours: 48}}],
    urgent_steps: [{{key: 'u1', label: 'Urgent review', role: 'approver', approvals_required: 1, deadline_hours: 4}}],
  }},
}};
const selfPerms = [
  {{id: 'sp-1', revision: 1, subject: 'Dr One', actions: ['rule.activate'], starts_on: '2026-01-01', ends_on: null, reason: 'Cover', state: 'active', unusable_actions: [], ended: null}},
  {{id: 'sp-2', revision: 1, subject: 'Dr Two', actions: ['route.decide'], starts_on: '2026-01-01', ends_on: null, reason: 'Cover', state: 'active', unusable_actions: [], ended: null}},
];

let currentRoutes = [];
globalThis.fetch = async path => {{
  const u = String(path);
  if (u.startsWith('/api/review-routes')) return json({{routes: currentRoutes, total: currentRoutes.length, has_more: false}});
  if (u.startsWith('/api/self-approval')) return json({{actions: [{{key: 'rule.activate', label: 'Activate a rule'}}, {{key: 'route.decide', label: 'Decide a route'}}], permissions: selfPerms, limits: {{default_days: 30}}}});
  if (u.startsWith('/api/review-delegations')) return json({{delegations: [], reviewers: [], delegations_partial: false, reviewers_partial: false}});
  if (u.startsWith('/api/table-views')) return json({{views: []}});
  return json({{}});
}};

const runCase = async (roles, routes, phone) => {{
  currentRoutes = routes;
  pageActions.replaceChildren();
  const pane = el('div');
  main.replaceChildren(pane);
  const pageCtx = {{
    me: {{identity_id: 'u-' + roles.join('-'), display_name: 'Role User', organisation: {{timezone: 'UTC', week_start: 6}}, department: {{name: 'Dept'}}, roles, self_approval: []}},
    catalogues: {{}},
    ready: async () => {{}}, refresh: async () => {{}}, navigate() {{}}, setWorkspace() {{}},
    permits: (...caps) => caps.some(c => hasAccess(roles, c)),
  }};
  await gov.routingPage(pageCtx, pane, {{phone}});
  liftHeader(pane);
  liftFooterStatus(main);
  await settle();
  const topBadges = pageActions.querySelectorAll('[data-view-only]');
  const topButtons = pageActions.querySelectorAll('button').map(b => b.textContent.trim());
  const selfTable = pane.querySelectorAll('.dt').find(n => n.dataset?.table === 'self-approval') || null;
  const selfInlineCount = selfTable?.querySelector('.dt-count')?.textContent?.trim() || null;
  const routeActionButtons = pane.querySelectorAll('.route-card').flatMap(card =>
    card.querySelectorAll('.actions').flatMap(box => box.querySelectorAll('button').map(b => b.textContent.trim()))
  );
  return {{
    viewOnlyCount: topBadges.length,
    viewOnlyText: topBadges[0]?.textContent?.trim() || '',
    viewOnlyClasses: topBadges[0]?.className || '',
    topButtons,
    routeActionButtons,
    footerText: pageStatus.textContent.trim(),
    footerStatusNodes: pageStatus.querySelectorAll('.footer-status').length,
    selfInlineCount,
    selfSectionBlocksLift: !!selfTable?.closest('[data-no-footer-lift]'),
  }};
}};

console.log(JSON.stringify({{
  coordEmptyDesktop: await runCase(['coordinator'], [], false),
  coordActiveDesktop: await runCase(['coordinator'], [activeRoute], false),
  coordEmptyPhone: await runCase(['coordinator'], [], true),
  auditorEmptyDesktop: await runCase(['auditor'], [], false),
  auditorActiveDesktop: await runCase(['auditor'], [activeRoute], false),
  approverEmptyDesktop: await runCase(['approver'], [], false),
  approverProposedDesktop: await runCase(['approver'], [proposedRoute], false),
  approverProposedPhone: await runCase(['approver'], [proposedRoute], true),
  progLeadDesktop: await runCase(['programme_lead'], [activeRoute], false),
  progLeadPhone: await runCase(['programme_lead'], [activeRoute], true),
  adminEmptyDesktop: await runCase(['admin'], [], false),
  adminActiveDesktop: await runCase(['admin'], [activeRoute], false),
  adminActivePhone: await runCase(['admin'], [activeRoute], true),
}}));
process.exit(0);
""")
    # Coordinator: genuinely read-only everywhere; explicit View only marker and Review routes footer count.
    for key, expected_footer in (
        ('coordEmptyDesktop', '0 review routes'),
        ('coordActiveDesktop', '1 active review route'),
        ('coordEmptyPhone', '0 review routes'),
    ):
        case = got[key]
        assert case['viewOnlyCount'] == 1, (key, case)
        assert case['viewOnlyText'] == 'View only', (key, case)
        assert 'badge' in case['viewOnlyClasses'] and 'neutral' in case['viewOnlyClasses'], (key, case)
        assert case['topButtons'] == [] and case['routeActionButtons'] == [], (key, case)
        assert case['footerText'] == expected_footer, (key, case)
        assert case['footerStatusNodes'] == 1, (key, case)

    # Auditor: genuinely read-only; footer describes Review routes only, never lifts "2 permissions".
    for key, expected_footer in (
        ('auditorEmptyDesktop', '0 review routes'),
        ('auditorActiveDesktop', '1 active review route'),
    ):
        case = got[key]
        assert case['viewOnlyCount'] == 1 and case['viewOnlyText'] == 'View only', (key, case)
        assert case['topButtons'] == [] and case['routeActionButtons'] == [], (key, case)
        assert case['footerText'] == expected_footer, (key, case)
        assert 'permissions' not in case['footerText'], (key, case)
        assert case['selfInlineCount'] == '2 permissions', (key, case)
        assert case['selfSectionBlocksLift'] is True, (key, case)

    # Approver: holds Activate/Retire & Delegation actions -> no View only marker; footer never lifts "2 permissions".
    assert got['approverEmptyDesktop']['viewOnlyCount'] == 0
    assert got['approverEmptyDesktop']['footerText'] == '0 review routes'
    assert got['approverEmptyDesktop']['selfInlineCount'] == '2 permissions'
    assert got['approverProposedDesktop']['viewOnlyCount'] == 0
    assert got['approverProposedDesktop']['routeActionButtons'] == ['Activate route']
    assert got['approverProposedDesktop']['footerText'] == '1 review route · Built-in independent approval in use'
    assert got['approverProposedPhone']['viewOnlyCount'] == 0
    assert got['approverProposedPhone']['routeActionButtons'] == ['Activate route']
    assert got['approverProposedPhone']['footerText'] == '1 review route · Built-in independent approval in use'

    # Programme lead: writable on desktop (delegation), read-only on phone (delegation is desktop-only).
    assert got['progLeadDesktop']['viewOnlyCount'] == 0
    assert got['progLeadDesktop']['footerText'] == '1 active review route'
    assert got['progLeadDesktop']['selfInlineCount'] == '2 permissions'
    assert got['progLeadPhone']['viewOnlyCount'] == 1
    assert got['progLeadPhone']['viewOnlyText'] == 'View only'
    assert got['progLeadPhone']['footerText'] == '1 active review route'

    # Admin: writable on desktop (Propose review route; no View only); read-only on phone without approver.
    assert got['adminEmptyDesktop']['viewOnlyCount'] == 0
    assert got['adminEmptyDesktop']['topButtons'] == ['Propose review route']
    assert got['adminEmptyDesktop']['footerText'] == '0 review routes'
    assert got['adminEmptyDesktop']['selfInlineCount'] == '2 permissions'
    assert got['adminActiveDesktop']['viewOnlyCount'] == 0
    assert got['adminActiveDesktop']['footerText'] == '1 active review route'
    assert got['adminActiveDesktop']['selfInlineCount'] == '2 permissions'
    assert got['adminActivePhone']['viewOnlyCount'] == 1
    assert got['adminActivePhone']['viewOnlyText'] == 'View only'
    assert got['adminActivePhone']['topButtons'] == []
    assert got['adminActivePhone']['footerText'] == '1 active review route'


def test_access_tabs_switch_view_only_markers_and_footer_counts_cleanly(client_modules):
    access_src = (client_modules / 'access_page.js').read_text(encoding='utf-8')
    role_order = cut(access_src, r'\n(export const ROLE_ORDER = \[.*?\];)\n').replace('export ', '', 1)
    access_fn = cut(access_src, r'\n(export async function accessPage\(target, data, tab, host\) \{.*?\n\})\n').replace('export ', '', 1)

    api_url = json.dumps((client_modules / 'api.js').as_uri())
    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    picker_url = json.dumps((client_modules / 'date_picker.js').as_uri())
    gen_url = json.dumps((client_modules / 'generated.js').as_uri())
    terms_url = json.dumps((client_modules / 'terms.js').as_uri())
    bulk_url = json.dumps((client_modules / 'bulk.js').as_uri())
    table_url = json.dumps((client_modules / 'table_view.js').as_uri())
    accounts_url = json.dumps((client_modules / 'accounts.js').as_uri())
    grants_url = json.dumps((client_modules / 'role_grants.js').as_uri())
    gov_url = json.dumps((client_modules / 'governance.js').as_uri())

    got = _run_node(PERMISSIONS_DOM + f"""
(async () => {{
const domHelpers = await import({dom_url});
const datePicker = await import({picker_url});
const generated = await import({gen_url});
const termsMod = await import({terms_url});
const bulkMod = await import({bulk_url});
const tableMod = await import({table_url});
const accountsMod = await import({accounts_url});
const grantsMod = await import({grants_url});
const govMod = await import({gov_url});

bulkMod.setBulkContext({{conditionFields: () => [], choices: () => undefined, permits: () => true, labelOf: (_, id) => id}});
domHelpers.setWeekStart(1, 'UTC');

const {{
  el, button, formButton, sectionHead, showDialog, note, formDialog, field, select, area,
  notify, formatDate, formatTime, dateUnits, statusBadge, viewOnlyBadge, plural, withIcon,
  CAPABILITY, roleForCapability, roleLabel, hasAccess, grants, liftFooterStatus,
}} = domHelpers;
const {{lastDayIncluded, dateRange, dateValue, lastIncludedDate}} = datePicker;
const {{INSTALLATION_ADMIN_ROLE, ROLE_NAMES}} = generated;
const {{TERMS}} = termsMod;
let day = '2026-05-31', peopleSpec;
const departmentToday = () => day;
const dataTable = spec => {{
  if (spec.id === 'access') peopleSpec = spec;
  return tableMod.dataTable(spec);
}};
const {{
  accessPeopleEmptyState, orderSignInIdentities, signInStatusRank,
  signInCell, signInDetailsText, signInPersonText,
}} = accountsMod;
const {{grantRefusal}} = grantsMod;

let me = {{identity_id: 'id-admin', display_name: 'Department Admin', roles: ['admin'], organisation: {{timezone: 'UTC', week_start: 1}}, department: {{name: 'Dept'}}, self_approval: []}};
const permits = (...caps) => caps.some(c => hasAccess(me.roles, c));
const may = p => grants(me.roles, p);
const zone = () => 'UTC';
const {{strict: assert}} = await import('node:assert');
const {{ApiError, readOutcome}} = await import({api_url});
const {{readFailed}} = domHelpers;
let mode = 'password_only', modeReads = 0, retried;
const get = async (path, options) => {{
  if (path !== '/auth/config') return {{people: []}};
  modeReads++;
  assert.equal(options?.fresh, true);
  if (mode instanceof Error) throw mode;
  return {{mode}};
}};
const retryRefresh = () => {{ retried = openTab('people'); }};
const ctx = () => ({{me, catalogues: {{}}, ready: async () => {{}}, refresh: async () => {{}}, navigate() {{}}, setWorkspace() {{}}, permits}});
const rows = () => [];
const fullNameOf = () => '';
const peopleChoices = () => [];
const inviteDialog = () => {{}};
const onboardingPanel = () => {{}};
const refresh = async () => {{}};
const navigate = () => {{}};
const command = async () => ({{}});
const grantOverlap = () => '';
const activeOn = (b, day) => !b.revoked && b.starts_on <= day && (!b.ends_on || b.ends_on > day);
const runBulk = async () => {{}};
const confirmAction = () => {{}};
const linkDialog = () => {{}};

{role_order}
{access_fn}
const accessHost = () => ({{me: () => me, ctx, permits, may, zone, rows, refresh, retryRefresh, navigate}});

const accessPayload = {{
  accounts_enabled: true,
  accounts: {{}},
  identities: [
    {{id: 'id-admin', display_name: 'Department Admin', disabled: false, revision: 1}},
    {{id: 'id-coord', display_name: 'Rota Coordinator', disabled: false, revision: 1}},
    {{id: 'id-auditor', display_name: 'Quality Auditor', disabled: false, revision: 1}},
  ],
  bindings: [
    {{id: 'b-1', identity_id: 'id-admin', role: 'admin', starts_on: '2026-01-01', ends_on: null, revoked: false, revision: 1}},
    {{id: 'b-2', identity_id: 'id-coord', role: 'coordinator', starts_on: '2026-01-01', ends_on: null, revoked: false, revision: 1}},
    {{id: 'b-3', identity_id: 'id-coord', role: 'approver', starts_on: '2026-02-01', ends_on: '2026-06-01', revoked: false, revision: 1}},
    {{id: 'b-4', identity_id: 'id-auditor', role: 'auditor', starts_on: '2026-01-01', ends_on: null, revoked: false, revision: 1}},
  ],
}};

globalThis.fetch = async path => {{
  const u = String(path);
  if (u.startsWith('/api/review-routes')) return json({{routes: [], total: 0, has_more: false}});
  if (u.startsWith('/api/self-approval')) return json({{
    actions: [{{key: 'rule.activate', label: 'Activate a rule'}}],
    permissions: [
      {{id: 'sp-1', revision: 1, subject: 'Dr One', actions: ['rule.activate'], starts_on: '2026-01-01', ends_on: null, reason: 'Cover', state: 'active', unusable_actions: [], ended: null}},
      {{id: 'sp-2', revision: 1, subject: 'Dr Two', actions: ['rule.activate'], starts_on: '2026-01-01', ends_on: null, reason: 'Cover', state: 'active', unusable_actions: [], ended: null}},
    ],
    limits: {{default_days: 30}},
  }});
  if (u.startsWith('/api/review-delegations')) return json({{delegations: [], reviewers: [], delegations_partial: false, reviewers_partial: false}});
  if (u.startsWith('/api/table-views')) return json({{views: []}});
  return json({{}});
}};

const {{pageStatus, pageActions, liftHeader}} = _installShell();
const main = el('main', {{id: 'main'}});
document.body.append(main);

const openTab = async (tab) => {{
  pageActions.replaceChildren();
  const panel = el('div');
  main.replaceChildren(panel);
  if (tab === 'routes') await govMod.routingPage(ctx(), panel, {{phone: false}});
  else await accessPage(panel, Promise.resolve(accessPayload), tab, accessHost());
  liftHeader(panel);
  liftFooterStatus(main);
  await settle();
  return {{
    panel,
    viewOnlyCount: pageActions.querySelectorAll('[data-view-only]').length,
    viewOnlyText: pageActions.querySelector('[data-view-only]')?.textContent?.trim() || '',
    topButtons: pageActions.querySelectorAll('button').map(b => b.textContent.trim()),
    footerText: pageStatus.textContent.trim(),
    dtCount: panel.querySelectorAll('.dt').length,
  }};
}};

// Admin cycles across all 3 tabs and filters both table-backed tabs.
const adminPeople = await openTab('people');
const peopleSearch = adminPeople.panel.querySelector('input[type="search"]');
peopleSearch.value = 'Coordinator';
peopleSearch.dispatchEvent(new Event('input', {{bubbles: true}}));
await new Promise(r => setTimeout(r, 150));
const adminPeopleFiltered = pageStatus.textContent.trim();

const adminRoutes = await openTab('routes');

const adminHistory = await openTab('history');
const historySearch = adminHistory.panel.querySelector('input[type="search"]');
historySearch.value = 'Coordinator';
historySearch.dispatchEvent(new Event('input', {{bubbles: true}}));
await new Promise(r => setTimeout(r, 150));
const adminHistoryFiltered = pageStatus.textContent.trim();

// Switching back to People & roles clears View only and restores people count.
peopleSearch.value = '';
const adminPeopleBack = await openTab('people');
assert.equal(modeReads, 2); // No lookup for routes or history.
assert.ok(adminPeople.topButtons.includes('Onboard staff'));
mode = 'institutional_only';
const institutional = await openTab('people');
assert.ok(!institutional.topButtons.includes('Onboard staff'));
assert.ok(!institutional.panel.querySelector('.read-failed'));
for (mode of [undefined, 'unknown', new ApiError('READ_UNAVAILABLE', 'Connection lost.', 0)]) {{
  const failed = await openTab('people');
  assert.ok(!failed.topButtons.includes('Onboard staff'));
  assert.ok(failed.topButtons.includes('Invite person'));
  assert.ok(failed.topButtons.includes('Add institutional sign-in'));
  const retry = failed.panel.querySelector('.read-failed').querySelector('button');
  assert.equal(retry.textContent.trim(), 'Retry');
  mode = 'both';
  retried = undefined;
  retry.click();
  assert.ok((await retried).topButtons.includes('Onboard staff'));
}}
for (const code of ['PAGE_LEFT', 'SESSION_CHANGED']) {{
  mode = new ApiError(code, '', 0);
  const panel = el('div', {{}}, 'Current page');
  await assert.rejects(accessPage(panel, Promise.resolve(accessPayload), 'people', accessHost()), e => e === mode);
  assert.equal(panel.textContent, 'Current page');
}}
mode = 'both';
// Reuse the response across midnight, then replace its grants for the same account.
// Filter/search/sort, chips and actions must not walk unrelated bindings on each lookup.
const coord = accessPayload.identities[1];
let reads = 0;
const bindings = [
  {{...accessPayload.bindings[2], id: 'next', starts_on: '2026-06-01', ends_on: null}},
  ...accessPayload.bindings,
  {{...accessPayload.bindings[1], id: 'revoked', revoked: true}},
].map(b => ({{...b, get identity_id() {{ reads++; return b.identity_id; }}}}));
const renderPeople = async grants => {{
  const start = reads;
  await accessPage(el('div'), Promise.resolve({{...accessPayload, accounts_enabled: false, bindings: grants}}), 'people', accessHost());
  assert.ok(reads - start <= grants.length, 'render read binding identities more than once');
  const table = peopleSpec, roles = table.columns.find(c => c.key === 'roles');
  return () => {{
    const before = reads;
    const result = [roles.text(coord), roles.facet(coord), roles.sort(coord),
      roles.cell(coord).querySelectorAll('.role-chip').length,
      table.rowActions(coord).map(a => a.label).filter(label => label.startsWith('Remove '))];
    assert.equal(reads, before, 'role lookups rescanned bindings');
    return result;
  }};
}};
const yesterday = await renderPeople(bindings);
const expected = ['Approver Scheduled Coordinator Current Approver Current',
  ['Approver', 'Coordinator', 'Approver'], 3, 3,
  ['Remove Approver role', 'Remove Coordinator role', 'Remove Approver role']];
assert.deepEqual(yesterday(), expected);
day = '2026-06-01';
const today = await renderPeople(bindings);
assert.deepEqual(today(), ['Approver Current Coordinator Current', ['Approver', 'Coordinator'], 2, 2,
  ['Remove Approver role', 'Remove Coordinator role']]);
const replaced = await renderPeople([]);
assert.deepEqual(replaced(), ['', ['No current role'], 0, 0, []]);
assert.deepEqual(yesterday(), expected);

const beforeDisabled = modeReads;
accessPayload.accounts_enabled = false;
const disabled = await openTab('people');
assert.ok(!disabled.topButtons.includes('Onboard staff'));
assert.ok(disabled.topButtons.includes('Add institutional sign-in'));
accessPayload.accounts_enabled = true;

// Operator and installation_admin hold role-grant actions on People & roles -> no View only marker.
me = {{...me, identity_id: 'id-op', roles: ['operator']}};
const operatorPeople = await openTab('people');
me = {{...me, identity_id: 'id-ia', roles: ['installation_admin']}};
const installAdminPeople = await openTab('people');

// Fallback viewer with no grantable roles on People & roles -> explicit View only marker, no Give a role action.
me = {{...me, identity_id: 'id-ro', roles: ['auditor']}};
const readOnlyPeople = await openTab('people');
assert.equal(modeReads, beforeDisabled); // Neither disabled accounts nor non-admin roles need the mode.
for (const tab of [operatorPeople, installAdminPeople, readOnlyPeople])
  assert.ok(!tab.topButtons.includes('Onboard staff'));
const readOnlyTbody = readOnlyPeople.panel.querySelector('tbody');
const readOnlyActionBtns = readOnlyTbody ? readOnlyTbody.querySelectorAll('button').map(b => b.textContent.trim()) : [];

console.log(JSON.stringify({{
  adminPeople: {{...adminPeople, panel: undefined, filtered: adminPeopleFiltered}},
  adminRoutes: {{...adminRoutes, panel: undefined}},
  adminHistory: {{...adminHistory, panel: undefined, filtered: adminHistoryFiltered}},
  adminPeopleBack: {{...adminPeopleBack, panel: undefined}},
  operatorPeople: {{...operatorPeople, panel: undefined}},
  installAdminPeople: {{...installAdminPeople, panel: undefined}},
  readOnlyPeople: {{...readOnlyPeople, panel: undefined, actionBtns: readOnlyActionBtns}},
}}));
process.exit(0);
}})().catch(err => {{ console.error(err); process.exit(1); }});
""")
    # Admin: People & roles (writable), Review routes (writable), Role history (read-only), back to People & roles.
    assert got['adminPeople']['viewOnlyCount'] == 0
    assert 'Invite person' in got['adminPeople']['topButtons']
    assert got['adminPeople']['footerText'] == '3 people'
    assert got['adminPeople']['filtered'] == '1 of 3 people'

    assert got['adminRoutes']['viewOnlyCount'] == 0
    assert got['adminRoutes']['topButtons'] == ['Propose review route']
    assert got['adminRoutes']['footerText'] == '0 review routes'

    assert got['adminHistory']['viewOnlyCount'] == 1
    assert got['adminHistory']['viewOnlyText'] == 'View only'
    assert got['adminHistory']['topButtons'] == []
    assert got['adminHistory']['dtCount'] == 1
    assert got['adminHistory']['footerText'] == '4 grants'
    assert got['adminHistory']['filtered'] == '2 of 4 grants'

    assert got['adminPeopleBack']['viewOnlyCount'] == 0
    assert 'Invite person' in got['adminPeopleBack']['topButtons']
    # Note: table state persisted the 'Coordinator' search string until cleared on that table instance;
    # either way the footer describes ONLY the active People & roles collection (never grants or routes).
    assert 'people' in got['adminPeopleBack']['footerText']
    assert 'grants' not in got['adminPeopleBack']['footerText']

    # Operator & installation_admin hold role-management actions -> no View only marker.
    assert got['operatorPeople']['viewOnlyCount'] == 0
    assert 'people' in got['operatorPeople']['footerText']
    assert got['installAdminPeople']['viewOnlyCount'] == 0
    assert 'people' in got['installAdminPeople']['footerText']

    # Read-only viewer fallback on People & roles -> explicit View only marker and no row action buttons.
    assert got['readOnlyPeople']['viewOnlyCount'] == 1
    assert got['readOnlyPeople']['viewOnlyText'] == 'View only'
    assert got['readOnlyPeople']['topButtons'] == []
    assert got['readOnlyPeople']['actionBtns'] == []


def test_inner_tabs_never_leak_hidden_tab_footer_status(client_modules):
    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    table_url = json.dumps((client_modules / 'table_view.js').as_uri())
    got = _run_node(PERMISSIONS_DOM + f"""
const {{el, tabs, footerStatus, liftFooterStatus}} = await import({dom_url});
const {{dataTable}} = await import({table_url});
const {{pageStatus}} = _installFooterShell();
const main = el('main', {{id: 'main'}});
document.body.append(main);

globalThis.fetch = async () => json({{views: []}});

const tabBTable = dataTable({{
  id: 'inner-tab-b',
  noun: ['item', 'items'],
  rows: [{{id: '1', name: 'Alpha'}}, {{id: '2', name: 'Beta'}}],
  rowId: r => r.id,
  columns: [{{key: 'name', label: 'Name', text: r => r.name, cell: r => r.name}}],
}});
const wrap = tabs('Inner sections', [
  ['a', 'First', () => el('div', {{}}, el('p', {{}}, 'Panel A'), footerStatus(el('span', {{class: 'muted'}}, 'Tab A summary')))],
  ['b', 'Second', () => tabBTable.root],
  ['c', 'Third', () => el('div', {{}}, el('p', {{}}, 'Panel C'), footerStatus(el('span', {{class: 'muted'}}, 'Tab C summary')))],
], 'a');
main.replaceChildren(wrap);
liftFooterStatus(main);
const onA1 = pageStatus.textContent.trim();

const tabButtons = wrap.querySelectorAll('[role="tab"]');
tabButtons[1].click();
const onB = pageStatus.textContent.trim();

tabButtons[2].click();
const onC = pageStatus.textContent.trim();

tabButtons[0].click();
const onA2 = pageStatus.textContent.trim();

console.log(JSON.stringify({{onA1, onB, onC, onA2}}));
process.exit(0);
""")
    assert got == {
        'onA1': 'Tab A summary',
        'onB': '2 items',
        'onC': 'Tab C summary',
        'onA2': 'Tab A summary',
    }
