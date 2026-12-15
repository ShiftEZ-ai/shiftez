"""Unit and CSS guards keeping the Urgent approval card full column width on Access -> Review routes.

Verifies two invariants without launching a browser:
1. Compiled `routingPage()` renders the Urgent approval card as a block-level `div.panel.urgent-route-state`
   inside `section.urgent-route`, sharing the same parent column and `.panel` surface contract as sibling
   cards above (`section.panel.route-default` / `section.panel.route-card`) and below (self-approval
   `section > div.panel`) on both desktop and phone views.
2. `apps/web/public/assets/app.css` excludes `.panel` from the `.page p` prose width cap, keeps
   `.urgent-route-state` at `display: flex` and `max-width: none`, uses a full-width single-column
   `.page-tabs-wrap` grid, and introduces no narrowing width or max-width rule on the Review routes cards
   at desktop or narrow breakpoints.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from tests.test_client_form_answers import FORM_DOM
from tests.test_css_cascade_layers_guard import _iter_css_nodes, _strip_css_comments

ROOT = Path(__file__).resolve().parents[1]
APP_CSS = ROOT / 'apps/web/public/assets/app.css'


def _run_routing_page(client_modules, routes: list[dict], *, phone: bool) -> dict:
    gov_url = json.dumps((client_modules / 'governance.js').as_uri())
    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    payload = json.dumps({'routes': routes, 'phone': phone})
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
  setTimeout, clearTimeout, innerHeight: 900, innerWidth: {390 if phone else 1440}, scrollY: 0,
  localStorage: globalThis.localStorage,
  location: {{origin: 'http://localhost', pathname: '/', hash: '#access/routes', href: 'http://localhost/#access/routes'}},
}});
globalThis.matchMedia = () => ({{matches: {str(phone).lower()}, addEventListener() {{}}}});
const input = {payload};
globalThis.fetch = async path => {{
  const url = String(path);
  if (url.includes('/api/review-routes')) {{
    return json({{routes: input.routes, total: input.routes.length, has_more: false}});
  }}
  if (url.includes('/api/self-approval')) {{
    return json({{actions: [{{key: 'route.decide', label: 'Decide review route'}}], permissions: [], limits: {{default_days: 30}}}});
  }}
  if (url.includes('/api/review-delegations')) {{
    return json({{delegations: [], reviewers: [], delegations_partial: false, reviewers_partial: false}});
  }}
  return json({{}});
}};
const RealDate = Date;
const FIXED_MS = RealDate.parse('2026-12-15T12:00:00Z');
globalThis.Date = class extends RealDate {{
  constructor(...args) {{ super(...(args.length ? args : [FIXED_MS])); }}
  static now() {{ return FIXED_MS; }}
}};
const dom = await import({dom_url});
dom.setWeekStart(6, 'UTC');
const gov = await import({gov_url});
const target = document.createElement('div');
target.id = 'page-tab-panel';
document.body.append(target);
const pageCtx = {{
  ...ctx,
  me: {{
    ...ctx.me,
    identity_id: 'admin-1',
    display_name: 'Admin User',
    roles: ['admin', 'approver'],
  }},
}};
await gov.routingPage(pageCtx, target, {{phone: input.phone}});

const directChildren = target.children.map(node => ({{
  tag: node.tagName,
  classes: (node.className || '').split(/\\s+/).filter(Boolean),
}}));
const urgentSection = target.querySelector('section.urgent-route');
const urgentCard = urgentSection ? urgentSection.querySelector('.urgent-route-state') : null;
const topCard = target.querySelector('.route-default, .route-card');
const selfApprovalTable = target.all().find(n => n.dataset?.table === 'self-approval' || n.getAttribute('data-table') === 'self-approval') || null;
const selfApprovalCard = selfApprovalTable ? selfApprovalTable.closest('.panel') : null;
const selfApprovalSection = selfApprovalCard ? selfApprovalCard.parentElement : null;

console.log(JSON.stringify({{
  directChildren,
  topCard: topCard ? {{
    tag: topCard.tagName,
    classes: (topCard.className || '').split(/\\s+/).filter(Boolean),
    parentIsTarget: topCard.parentElement === target,
  }} : null,
  urgentSection: urgentSection ? {{
    tag: urgentSection.tagName,
    classes: (urgentSection.className || '').split(/\\s+/).filter(Boolean),
    parentIsTarget: urgentSection.parentElement === target,
    hasChangeButton: !!urgentSection.querySelector('.section-head button'),
  }} : null,
  urgentCard: urgentCard ? {{
    tag: urgentCard.tagName,
    classes: (urgentCard.className || '').split(/\\s+/).filter(Boolean),
    parentIsUrgentSection: urgentCard.parentElement === urgentSection,
    text: urgentCard.textContent,
  }} : null,
  selfApprovalCard: selfApprovalCard ? {{
    tag: selfApprovalCard.tagName,
    classes: (selfApprovalCard.className || '').split(/\\s+/).filter(Boolean),
    sectionTag: selfApprovalSection ? selfApprovalSection.tagName : null,
    sectionParentIsTarget: selfApprovalSection ? selfApprovalSection.parentElement === target : false,
  }} : null,
  failures,
}}));
process.exit(0);
"""
    result = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data['failures'] == [], data['failures']
    return data


def _collect_css_rules(css: str) -> list[tuple[tuple[str, ...], str, dict[str, str]]]:
    """Return (at_rules, selector, declarations) for every style rule across layers and media/container blocks."""
    clean = _strip_css_comments(css)
    rules: list[tuple[tuple[str, ...], str, dict[str, str]]] = []

    def walk(text: str, at_rules: tuple[str, ...]) -> None:
        for kind, header, body, _, _ in _iter_css_nodes(text):
            if kind == 'statement':
                continue
            if header.startswith('@layer'):
                walk(body, at_rules)
                continue
            if header.startswith(('@media', '@container', '@supports')):
                walk(body, at_rules + (header,))
                continue
            if header.startswith('@'):
                continue
            decls: dict[str, str] = {}
            for part in body.split(';'):
                chunk = part.strip()
                if ':' in chunk:
                    prop, val = chunk.split(':', 1)
                    decls[prop.strip().lower()] = ' '.join(val.strip().lower().split())
            for sel in header.split(','):
                s = ' '.join(sel.strip().split())
                if s:
                    rules.append((at_rules, s, decls))

    walk(clean, ())
    return rules


def test_review_routes_urgent_card_shares_column_panel_structure_without_routes(client_modules):
    rendered = _run_routing_page(client_modules, [], phone=False)

    assert rendered['topCard'] == {
        'tag': 'SECTION',
        'classes': ['panel', 'route-default'],
        'parentIsTarget': True,
    }
    assert rendered['urgentSection'] == {
        'tag': 'SECTION',
        'classes': ['urgent-route'],
        'parentIsTarget': True,
        'hasChangeButton': True,
    }
    assert rendered['urgentCard']['tag'] == 'DIV'
    assert rendered['urgentCard']['classes'] == ['panel', 'urgent-route-state']
    assert rendered['urgentCard']['parentIsUrgentSection'] is True
    assert 'Off' in rendered['urgentCard']['text']
    assert rendered['selfApprovalCard'] == {
        'tag': 'DIV',
        'classes': ['panel'],
        'sectionTag': 'SECTION',
        'sectionParentIsTarget': True,
    }


def test_review_routes_urgent_card_shares_column_panel_structure_with_active_route_and_on_phone(client_modules):
    active_route = {
        'id': 'route-1',
        'revision': 1,
        'name': 'Standard rota route',
        'status': 'active',
        'purpose': 'rota',
        'starts_on': '2026-12-01',
        'ends_on': None,
        'created_by': 'admin-2',
        'definition': {
            'steps': [{'key': 'routine_1', 'label': 'Primary review', 'role': 'approver', 'approvals_required': 1, 'deadline_hours': 48}],
            'urgent_steps': [{'key': 'urgent_1', 'label': 'Immediate review', 'role': 'approver', 'approvals_required': 1, 'deadline_hours': 4}],
        },
    }

    desktop = _run_routing_page(client_modules, [active_route], phone=False)
    assert desktop['topCard']['tag'] == 'SECTION'
    assert desktop['topCard']['classes'] == ['panel', 'route-card']
    assert desktop['topCard']['parentIsTarget'] is True
    assert desktop['urgentCard']['tag'] == 'DIV'
    assert desktop['urgentCard']['classes'] == ['panel', 'urgent-route-state']
    assert desktop['urgentCard']['parentIsUrgentSection'] is True
    assert 'On' in desktop['urgentCard']['text']
    assert desktop['selfApprovalCard']['tag'] == 'DIV'
    assert desktop['selfApprovalCard']['classes'] == ['panel']
    assert desktop['selfApprovalCard']['sectionParentIsTarget'] is True

    phone = _run_routing_page(client_modules, [active_route], phone=True)
    assert phone['topCard']['classes'] == ['panel', 'route-card']
    assert phone['urgentSection']['parentIsTarget'] is True
    assert phone['urgentSection']['hasChangeButton'] is False
    assert phone['urgentCard']['tag'] == 'DIV'
    assert phone['urgentCard']['classes'] == ['panel', 'urgent-route-state']
    assert phone['urgentCard']['parentIsUrgentSection'] is True


def test_app_css_keeps_urgent_approval_and_sibling_route_cards_full_column_width():
    css = APP_CSS.read_text(encoding='utf-8')
    rules = _collect_css_rules(css)

    # Prose paragraphs may cap measure, but any `.panel` card must stay exempt from the 110ch cap.
    prose_p_rules = [
        (at, sel, decls)
        for at, sel, decls in rules
        if sel == '.page p' and 'max-width' in decls
    ]
    assert not prose_p_rules, f'bare `.page p` max-width rule would narrow `.panel` cards: {prose_p_rules}'
    exempt_p_rules = [
        decls
        for _, sel, decls in rules
        if sel == '.page p:not(.panel)' and decls.get('max-width') == '110ch'
    ]
    assert exempt_p_rules, 'expected `.page p:not(.panel){max-width:110ch}` in app.css'

    # The Urgent approval card uses block-level flex layout with explicit max-width:none.
    urgent_rules = [decls for at, sel, decls in rules if not at and sel == '.urgent-route-state']
    assert urgent_rules, 'expected `.urgent-route-state` rule in app.css'
    merged_urgent = {k: v for d in urgent_rules for k, v in d.items()}
    assert merged_urgent.get('display') == 'flex', merged_urgent
    assert merged_urgent.get('max-width') == 'none', merged_urgent

    # Single-column page tab wrapper stretches its panel across the full available track.
    tabs_wrap_rules = [decls for at, sel, decls in rules if not at and sel == '.page-tabs-wrap']
    assert tabs_wrap_rules, 'expected `.page-tabs-wrap` rule in app.css'
    merged_wrap = {k: v for d in tabs_wrap_rules for k, v in d.items()}
    assert merged_wrap.get('display') == 'grid', merged_wrap
    assert re.sub(r'\s+', '', merged_wrap.get('grid-template-columns', '')) == 'minmax(0,1fr)', merged_wrap

    # No rule at any breakpoint may narrow the Urgent approval section/card or sibling Review routes cards.
    card_targets = {'.urgent-route', '.urgent-route-state', '.route-default', '.route-card', '.panel'}
    narrowing_hits: list[str] = []
    for at, sel, decls in rules:
        if sel not in card_targets:
            continue
        max_w = decls.get('max-width')
        if max_w is not None and max_w not in {'none', '100%'}:
            narrowing_hits.append(f'{at} {sel} {{ max-width: {max_w} }}')
        w = decls.get('width')
        if w is not None and w not in {'auto', '100%'}:
            narrowing_hits.append(f'{at} {sel} {{ width: {w} }}')
        align = decls.get('align-self')
        if align is not None and align != 'stretch':
            narrowing_hits.append(f'{at} {sel} {{ align-self: {align} }}')
        disp = decls.get('display')
        if disp is not None and disp.startswith('inline'):
            narrowing_hits.append(f'{at} {sel} {{ display: {disp} }}')
    assert not narrowing_hits, 'Unexpected narrowing CSS rules on Review routes cards:\n' + '\n'.join(narrowing_hits)
