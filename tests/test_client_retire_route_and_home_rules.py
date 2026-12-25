"""Compiled-client tests for D-166: Retire review route consequence dialog and Home rule-changes row."""
from __future__ import annotations

import json
import subprocess

from tests.test_client_form_answers import FORM_DOM


def _run_retire_dialog(client_modules, route: dict, impact: dict | None) -> dict:
    gov_url = json.dumps((client_modules / 'governance.js').as_uri())
    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    payload = json.dumps({'route': route, 'impact': impact})
    script = FORM_DOM + f"""
globalThis.Element = N;
Object.defineProperty(N.prototype, 'placeholder', {{
  get() {{ return this.attrs.placeholder || ''; }},
  set(v) {{ this.attrs.placeholder = String(v); }},
  configurable: true,
}});
const store = new Map();
globalThis.localStorage = {{
  getItem: k => store.has(k) ? store.get(k) : null,
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: k => store.delete(k),
}};
globalThis.sessionStorage = globalThis.localStorage;
globalThis.window = Object.assign(new EventTarget(), {{
  setTimeout, clearTimeout, innerHeight: 900, innerWidth: 1440, scrollY: 0,
  localStorage: globalThis.localStorage,
  location: {{origin: 'http://localhost', pathname: '/', hash: '#access/routes', href: 'http://localhost/#access/routes'}},
}});
globalThis.matchMedia = () => ({{matches: false, addEventListener() {{}}}});
const input = {payload};
globalThis.fetch = async path => {{
  const url = String(path);
  if (url.includes('/api/review-routes')) {{
    const impacts = input.impact ? {{[input.route.id]: input.impact}} : {{}};
    return json({{routes: [input.route], total: 1, has_more: false, retire_impacts: impacts}});
  }}
  if (url.includes('/api/self-approval')) {{
    return json({{actions: [{{key: 'route.decide', label: 'Decide review route'}}], permissions: [], limits: {{default_days: 30}}}});
  }}
  if (url.includes('/api/review-delegations')) {{
    return json({{delegations: [], reviewers: [], delegations_partial: false, reviewers_partial: false}});
  }}
  return json({{}});
}};
const dom = await import({dom_url});
dom.setWeekStart(6, 'UTC');
const gov = await import({gov_url});
const target = document.createElement('div');
document.body.append(target);
const pageCtx = {{
  ...ctx,
  me: {{
    ...ctx.me,
    identity_id: 'approver-1',
    display_name: 'Approver User',
    roles: ['approver'],
  }},
  permits: (...keys) => dom.hasAccess(['approver'], ...keys),
}};
await gov.routingPage(pageCtx, target, {{phone: false}});
const retireBtn = target.all().find(n => n.tagName === 'BUTTON' && n.textContent.trim() === 'Retire route');
retireBtn.dispatchEvent(new Event('click'));
const dialog = document.body.all().find(n => n.tagName === 'DIALOG');
const impactBox = dialog?.all().find(n => (n.className || '').includes('retire-route-impact')) || null;
const items = impactBox ? impactBox.all().filter(n => n.tagName === 'LI').map(n => n.textContent.trim()) : [];
console.log(JSON.stringify({{
  title: dialog?.all().find(n => n.tagName === 'H2')?.textContent?.trim() || '',
  dialogText: dialog?.textContent?.trim() || '',
  impactText: impactBox?.textContent?.trim() || '',
  items,
}}));
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script],
                         capture_output=True, text=True, check=True, timeout=20)
    return json.loads(out.stdout)


def test_retire_route_dialog_shows_affected_rotas_and_replacement_authority(client_modules):
    route = {
        'id': 'rt-1', 'name': 'Autumn review route', 'purpose': 'rota', 'status': 'active',
        'starts_on': '2026-10-01', 'ends_on': '2026-12-31', 'created_by': 'admin-1', 'revision': 2,
        'definition': {'schema_version': 1, 'steps': [{'key': 'clinical', 'label': 'Clinical review', 'role': 'approver'}]},
    }
    impact = {
        'affected_rotas': [
            {'id': 'w1', 'name': 'October rota', 'status': 'submitted', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'},
            {'id': 'w2', 'name': 'November rota', 'status': 'approved', 'starts_on': '2026-11-01', 'ends_on': '2026-11-08'},
        ],
        'affected_rota_count': 2,
        'in_use_as_swap_route': False,
        'after_retirement': {
            'kind': 'replacement_required',
            'routes': [],
            'proposed_replacements': [{
                'id': 'rt-2', 'name': 'Winter route',
                'steps': [{'role': 'programme_lead', 'approvals_required': 1, 'label': 'Programme review'}],
            }],
        },
    }
    got = _run_retire_dialog(client_modules, route, impact)
    assert got['title'] == 'Retire review route'
    assert 'Then activate its replacement: until one is active, rotas in its dates cannot be submitted for review.' in got['dialogText']
    assert 'Affected rotas under review (2)' in got['impactText']
    assert any('October rota' in li and 'Waiting for approval' in li for li in got['items'])
    assert any('November rota' in li and 'Approved' in li for li in got['items'])
    assert 'Who approves afterward' in got['impactText']
    assert 'Nobody can submit or approve rotas in these dates until a replacement route is activated.' in got['impactText']
    assert 'Winter route (Programme lead)' in got['impactText']


def test_retire_route_dialog_shows_none_when_no_rotas_affected_and_built_in_authority(client_modules):
    route = {
        'id': 'rt-swap', 'name': 'Swap fast-track', 'purpose': 'swap', 'status': 'active',
        'starts_on': '2026-10-01', 'ends_on': '2026-12-31', 'created_by': 'admin-1', 'revision': 2,
        'definition': {'schema_version': 1, 'steps': [{'key': 'swap', 'label': 'Swap review', 'role': 'approver'}]},
    }
    impact = {
        'affected_rotas': [],
        'affected_rota_count': 0,
        'in_use_as_swap_route': False,
        'after_retirement': {'kind': 'built_in', 'routes': [], 'proposed_replacements': []},
    }
    got = _run_retire_dialog(client_modules, route, impact)
    assert 'None — no rota is currently under review on this route.' in got['impactText']
    assert 'Who approves afterward' in got['impactText']
    assert 'Built-in independent approval — one independent approver.' in got['impactText']


def test_retire_route_dialog_shows_fallback_route_and_blocked_swap_setting(client_modules):
    route = {
        'id': 'rt-swap', 'name': 'Swap route A', 'purpose': 'swap', 'status': 'active',
        'starts_on': '2026-10-01', 'ends_on': '2026-12-31', 'created_by': 'admin-1', 'revision': 2,
        'definition': {'schema_version': 1, 'steps': [{'key': 'swap', 'label': 'Swap review', 'role': 'approver'}]},
    }
    fallback_impact = {
        'affected_rotas': [],
        'affected_rota_count': 0,
        'in_use_as_swap_route': False,
        'after_retirement': {
            'kind': 'route',
            'routes': [{'id': 'rt-main', 'name': 'Department rota route',
                        'steps': [{'role': 'programme_lead', 'approvals_required': 1},
                                  {'role': 'approver', 'approvals_required': 2}]}],
            'proposed_replacements': [],
        },
    }
    got = _run_retire_dialog(client_modules, route, fallback_impact)
    assert 'Swap amendments will use Department rota route (Programme lead, then 2 approvers).' in got['impactText']

    blocked_impact = {
        'affected_rotas': [],
        'affected_rota_count': 0,
        'in_use_as_swap_route': True,
        'after_retirement': {'kind': 'blocked_swap_setting', 'routes': [], 'proposed_replacements': []},
    }
    blocked = _run_retire_dialog(client_modules, route, blocked_impact)
    assert 'Selected for swap amendments in Configuration › Swaps.' in blocked['impactText']


def test_home_rule_changes_row_names_changes_reach_and_navigation(client_modules):
    home_url = json.dumps((client_modules / 'home.js').as_uri())
    cases = [
        # Single rule with reach -> opens that rule's page
        {
            'key': 'rules', 'count': 1,
            'sample': [{'name': 'Night rest rule', 'by': 'Staff 01(test)'}],
            'reach': 'Junior Resident · Acute Clinic',
            'sample_reaches': ['Junior Resident · Acute Clinic'],
            'link_target': '#rules?source=pol-1',
        },
        # Two rules with distinct reach -> names both + reach, opens Rules filtered to waiting
        {
            'key': 'rules', 'count': 2,
            'sample': [
                {'name': 'Night rest rule', 'by': 'Coordinator'},
                {'name': 'Weekend cap', 'by': 'Coordinator'},
            ],
            'reach': 'Junior Resident, Acute Clinic',
            'sample_reaches': ['Junior Resident', 'Acute Clinic'],
            'link_target': '#rules?status=waiting',
        },
        # Five rules (3 sampled) -> names 3 + "and 2 more" + combined reach, opens Rules filtered to waiting
        {
            'key': 'rules', 'count': 5,
            'sample': [
                {'name': 'Night rest rule', 'by': 'Coordinator'},
                {'name': 'Weekend cap', 'by': 'Coordinator'},
                {'name': 'Clinic limit', 'by': 'Coordinator'},
            ],
            'reach': 'Everyone',
            'sample_reaches': ['Everyone', 'Junior Resident', 'Acute Clinic'],
            'link_target': '#rules?source=pol-1',  # even an older server link_target routes multi-rule to waiting list
        },
        # Backwards compatibility: single rule without reach
        {
            'key': 'rules', 'count': 1,
            'sample': [{'name': 'Legacy rule', 'by': 'Coordinator'}],
            'link_target': '#rules/legacy',
        },
    ]
    script = (
        f"const m = await import({home_url});"
        "const cases = JSON.parse(process.argv[1]);"
        "const out = cases.map(item => {"
        "  const went = [];"
        "  const ctx = {me: {organisation: {timezone: 'UTC'}, person_id: 'p0'}, catalogues: {}, navigate: t => went.push(t), setWorkspace: () => {}};"
        "  const [row] = m.needsOf(ctx, {}, {attention: [item], rotas: 1, my_requests: [], recent_changes: []});"
        "  row.go();"
        "  return {title: row.title, count: row.count, context: row.context, action: row.action, went};"
        "});"
        "console.log(JSON.stringify(out));"
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(cases)],
                         capture_output=True, text=True, check=True, timeout=15)
    single, pair, many, legacy = json.loads(out.stdout)

    assert single == {
        'title': 'Rule change', 'count': 1,
        'context': 'Night rest rule · Junior Resident · Acute Clinic · proposed by Staff 01(test)',
        'action': 'Review', 'went': ['rules?source=pol-1'],
    }
    assert pair == {
        'title': 'Rule changes', 'count': 2,
        'context': 'Night rest rule, Weekend cap · Junior Resident, Acute Clinic',
        'action': 'Review', 'went': ['rules?status=waiting'],
    }
    assert many == {
        'title': 'Rule changes', 'count': 5,
        'context': 'Night rest rule, Weekend cap, Clinic limit and 2 more · Everyone',
        'action': 'Review', 'went': ['rules?status=waiting'],
    }
    assert legacy == {
        'title': 'Rule change', 'count': 1,
        'context': 'Legacy rule · proposed by Coordinator',
        'action': 'Review', 'went': ['rules/legacy'],
    }


def test_rules_tree_status_waiting_query_filters_to_waiting_for_approval(client_modules):
    tree_url = json.dumps((client_modules / 'rules_tree.js').as_uri())
    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    script = FORM_DOM + f"""
globalThis.Element = N;
Object.defineProperty(N.prototype, 'placeholder', {{
  get() {{ return this.attrs.placeholder || ''; }},
  set(v) {{ this.attrs.placeholder = String(v); }},
  configurable: true,
}});
N.prototype.cloneNode = function() {{
  const copy = new N(this.tagName);
  copy.attrs = {{...this.attrs}};
  copy.text = this.text;
  return copy;
}};
const store = new Map();
globalThis.localStorage = {{
  getItem: k => store.has(k) ? store.get(k) : null,
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: k => store.delete(k),
}};
globalThis.sessionStorage = globalThis.localStorage;
globalThis.location = {{origin: 'http://localhost', pathname: '/', hash: '#rules?status=waiting', href: 'http://localhost/#rules?status=waiting'}};
globalThis.history = {{state: null, replaceState(_s, _t, u) {{ globalThis.location.hash = String(u); }}, pushState(_s, _t, u) {{ globalThis.location.hash = String(u); }}}};
globalThis.window = Object.assign(new EventTarget(), {{
  setTimeout, clearTimeout, innerHeight: 900, innerWidth: 1440, scrollY: 0,
  localStorage: globalThis.localStorage,
  location: globalThis.location,
  history: globalThis.history,
  matchMedia: () => ({{matches: false, addEventListener() {{}}}}),
}});
globalThis.matchMedia = globalThis.window.matchMedia;
globalThis.fetch = async () => json({{views: []}});
const dom = await import({dom_url});
dom.setWeekStart(6, 'UTC');
const tree = await import({tree_url});
const target = document.createElement('div');
document.body.append(target);
const data = {{
  families: [{{id: 'rest', name: 'Rest'}}],
  day: '2026-10-04',
  attention: [],
  catalogue_version: 2,
  entries: [
    {{
      id: 'min_rest', name: 'Minimum rest', family: 'rest', description: 'Rest between duties',
      numbers: {{min: [{{kind: 'min_rest', field: 'hours'}}]}},
      rule: {{id: 'pol-active', revision: 1, status: 'active', definition: {{rule: {{kind: 'catalogue', id: 'min_rest', on: true, lines: [{{id: 'l1', numbers: {{min: {{value: 11, level: 'mandatory'}}}}}}]}}}}}},
      proposed: null, reach: {{l1: 5}}, people: 5, overlaps: 0,
    }},
    {{
      id: 'weekend_cap', name: 'Weekend cap', family: 'rest', description: 'Weekend limit',
      numbers: {{max: [{{kind: 'max_consecutive_weekends', field: 'weekends'}}]}},
      rule: null,
      proposed: {{id: 'pol-prop', revision: 1, status: 'proposed', definition: {{rule: {{kind: 'catalogue', id: 'weekend_cap', on: true, lines: [{{id: 'l2', numbers: {{max: {{value: 2, level: 'mandatory'}}}}}}]}}}}, diff: {{}}}},
      reach: {{l2: 5}}, people: 5, overlaps: 0,
    }},
  ],
}};
const pageCtx = {{
  ...ctx,
  me: {{...ctx.me, identity_id: 'approver-1', display_name: 'Approver User', roles: ['approver']}},
  permits: (...keys) => dom.hasAccess(['approver'], ...keys),
  catalogues: {{...ctx.catalogues, policies: [], exceptions: [], tags: []}},
}};
tree.rulesDatabase(pageCtx, target, data, {{parts: [], openTag: () => {{}}, navigate: () => {{}}}}, false, async () => {{}});
const text = target.textContent;
const persisted = JSON.parse(store.get('rota.rules.tree.approver-1.' + pageCtx.me.department.id) || '{{}}');
console.log(JSON.stringify({{
  filters: persisted.filters || {{}},
  showsProposed: text.includes('Weekend cap'),
  hidesActiveOnly: !text.includes('Minimum rest'),
}}));
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script],
                         capture_output=True, text=True, check=True, timeout=20)
    got = json.loads(out.stdout)
    assert got['filters'] == {'state': ['Waiting for approval']}
    assert got['showsProposed'] is True
    assert got['hidesActiveOnly'] is True
