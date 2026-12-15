"""CSS contract and compiled-client unit tests for phone Saved view readability in the shared collection toolbar.

Verifies at the single source (`apps/web/public/assets/app.css` and `apps/web/src/table_view.ts`) that on phone
viewports (<= 720 px, including 390 px):
1. `.dt-view-warn` keeps `flex-shrink: 0` (`flex: 0 0 auto`) with no shrinking, overflow clipping, or ellipsis on
   `.dt-view-warn` or `.dt-view-warn-words`, so attention badges stay whole (never truncated to "1.").
2. `.dt-toolbar > .dt-saved` gets its own full row (`flex: 1 1 100%; max-width: 100%`) whenever sharing row 1 would
   crush its label or badge: when an attention badge is shown (Rules, Requests), when Requests adds `.request-wishes`,
   or inside a padded `.panel` collection toolbar with 4+ sibling `.dt-tool` controls (Access tabs, Requests without
   wishes, People), while full-bleed toolbars without warnings (`.planner-toolbar`, Rules without warnings) keep
   their compact row-1 layout beside `flex: none` icon tools and 44 px phone touch targets.
3. The compiled `collectionToolbar` emits the exact direct-child structure targeted by those selectors across
   Requests, Rules, and Access toolbar configurations.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from tests.test_client_form_answers import FORM_DOM
from tests.test_css_cascade_layers_guard import _iter_css_nodes, _strip_css_comments

ROOT = Path(__file__).resolve().parents[1]
APP_CSS_PATH = ROOT / 'apps/web/public/assets/app.css'


def _parse_decls(body: str) -> dict[str, str]:
    decls: dict[str, str] = {}
    for part in body.split(';'):
        chunk = part.strip()
        if ':' in chunk:
            prop, val = chunk.split(':', 1)
            decls[prop.strip().lower()] = ' '.join(val.split())
    return decls


def _collect_rules(css: str) -> list[tuple[str | None, tuple[str, ...], str, dict[str, str]]]:
    """Return (layer, at_rules, selector, decls) for every style rule in `css`."""
    clean = _strip_css_comments(css)
    rules: list[tuple[str | None, tuple[str, ...], str, dict[str, str]]] = []

    def walk(text: str, layer: str | None, at_rules: tuple[str, ...]) -> None:
        for kind, header, body, _, _ in _iter_css_nodes(text):
            if kind == 'statement':
                continue
            if header.startswith('@layer'):
                walk(body, header[len('@layer'):].strip() or None, at_rules)
            elif header.startswith(('@media', '@container', '@supports')):
                walk(body, layer, at_rules + (re.sub(r'\s+', '', header).lower(),))
            elif not header.startswith('@'):
                for sel in header.split(','):
                    rules.append((layer, at_rules, ' '.join(sel.split()), _parse_decls(body)))

    walk(clean, None, ())
    return rules


def test_phone_saved_view_attention_badge_never_shrinks_or_truncates():
    rules = _collect_rules(APP_CSS_PATH.read_text(encoding='utf-8'))

    base_warn = [d for layer, ats, sel, d in rules if layer == 'screens' and not ats and sel == '.dt-view-warn']
    assert base_warn, 'expected base .dt-view-warn rule in @layer screens'
    merged_base = {k: v for d in base_warn for k, v in d.items()}
    assert merged_base.get('flex-shrink') == '0' or merged_base.get('flex') in ('none', '0 0 auto'), merged_base
    assert merged_base.get('white-space') == 'nowrap', merged_base

    phone_warn = [
        d for layer, ats, sel, d in rules
        if layer == 'screens' and '@media(max-width:720px)' in ats and sel.endswith('.dt-view-warn')
    ]
    assert phone_warn, 'expected phone @media(max-width:720px) rule locking .dt-view-warn flex-shrink: 0'
    for decls in phone_warn:
        assert decls.get('flex-shrink') == '0' or decls.get('flex') in ('none', '0 0 auto'), decls
        assert decls.get('overflow') != 'hidden', decls
        assert decls.get('min-width') != '0', decls

    # Never re-introduce truncation or ellipsis on .dt-view-warn or .dt-view-warn-words at any breakpoint.
    for _, _, sel, decls in rules:
        if '.dt-view-warn' in sel and not sel.endswith('>.dt-tool-label'):
            assert decls.get('text-overflow') != 'ellipsis', (sel, decls)
            assert decls.get('flex') != '0 1 auto', (sel, decls)


def test_phone_collection_toolbar_gives_saved_view_full_row_for_warnings_requests_and_panel_lists():
    rules = _collect_rules(APP_CSS_PATH.read_text(encoding='utf-8'))
    phone_screens = [
        (sel, decls)
        for layer, ats, sel, decls in rules
        if layer == 'screens' and '@media(max-width:720px)' in ats
    ]

    full_row_selectors = {
        sel for sel, decls in phone_screens
        if decls.get('flex') == '1 1 100%' and decls.get('max-width') == '100%'
    }
    expected_full_row = {
        '.dt-toolbar>.dt-saved:has(>.dt-view-warn:not(:empty))',
        '.dt-toolbar:not(.planner-toolbar):has(>.dt-saved):has(>.request-wishes)>.dt-saved',
        '.panel .dt-toolbar:not(.planner-toolbar):has(>.dt-saved ~ .dt-tool ~ .dt-tool ~ .dt-tool ~ .dt-tool)>.dt-saved',
    }
    assert expected_full_row <= full_row_selectors, (expected_full_row - full_row_selectors, full_row_selectors)

    # Full-bleed compact toolbars without warnings keep row-1 saved-view beside flex: none icon tools.
    base_saved = [d for sel, d in phone_screens if sel == '.dt-toolbar>.dt-saved']
    assert base_saved and base_saved[-1].get('flex') == '1 1 0', base_saved
    icon_tools = [d for sel, d in phone_screens if sel == '.dt-toolbar>.dt-tool:not(.dt-saved)']
    assert icon_tools and icon_tools[-1].get('flex') == 'none', icon_tools

    # Label truncates gracefully only if it exceeds its full row, while icons and dirty dot stay non-shrinking.
    label_rules = [d for sel, d in phone_screens if sel == '.dt-toolbar>.dt-saved>.dt-tool-label']
    assert label_rules and label_rules[-1].get('min-width') == '0' and label_rules[-1].get('text-overflow') == 'ellipsis'

    # WCAG 2.2 phone touch targets (>= 44 px) remain active in @layer utilities for .dt-tool.
    phone_util_targets = [
        (sel, decls)
        for layer, ats, sel, decls in rules
        if layer == 'utilities' and '@media(max-width:720px)' in ats and '.dt-tool' in sel
        and decls.get('min-width') == 'var(--target)' and decls.get('min-height') == 'var(--target)'
    ]
    assert phone_util_targets, 'expected 44 px --target rule for .dt-tool in @layer utilities'


def test_compiled_collection_toolbar_emits_saved_view_and_warning_dom_contract(client_modules):
    """Run compiled collectionToolbar for Requests, Rules, and Access shapes and verify direct-child DOM structure."""
    table_view_url = json.dumps((client_modules / 'table_view.js').as_uri())
    dom_helper_url = json.dumps((client_modules / 'dom.js').as_uri())

    script = FORM_DOM + f"""
    Object.defineProperty(N.prototype, 'placeholder', {{
      get() {{ return String(this.attrs.placeholder || ''); }},
      set(v) {{ this.attrs.placeholder = String(v); }},
      configurable: true,
    }});
    const ui = await import({dom_helper_url});
    const tv = await import({table_view_url});

    const buildBar = (label, viewName, defaultName, warnText, extraActions = []) => {{
      let warn = warnText;
      const bar = tv.collectionToolbar({{
        label,
        saved: {{
          name: () => viewName,
          defaultName: () => defaultName,
          dirty: () => false,
          warn: () => warn,
          items: () => [],
        }},
        search: {{ value: '', label: 'Search ' + label.toLowerCase(), placeholder: 'Search', onInput: () => {{}} }},
        filter: {{ count: () => 0, clear: () => {{}}, build: () => {{}} }},
        group: {{ options: [{{ key: 'k', label: 'Group' }}], value: () => '', set: () => {{}} }},
        sort: {{ options: [{{ key: 's', label: 'Sort' }}], value: () => null, set: () => {{}} }},
        view: {{ build: () => {{}} }},
        actions: extraActions,
      }});
      const inspect = () => {{
        const kids = bar.root.children;
        const saved = kids[0];
        const savedClasses = (saved.attrs.class || '').split(/\\s+/);
        const siblingTools = kids.slice(1).filter(n => (n.attrs.class || '').split(/\\s+/).includes('dt-tool'));
        const labelEl = saved.querySelector('.dt-tool-label');
        const warnEl = saved.querySelector('.dt-view-warn');
        const warnWords = saved.querySelector('.dt-view-warn-words');
        const icons = saved.children.filter(n => (n.attrs.class || '').split(/\\s+/).includes('icon'));
        return {{
          savedIsFirst: savedClasses.includes('dt-saved') && savedClasses.includes('dt-tool'),
          siblingToolCount: siblingTools.length,
          hasRequestWishes: kids.some(n => (n.attrs.class || '').split(/\\s+/).includes('request-wishes')),
          labelText: labelEl ? labelEl.textContent : '',
          warnEmpty: warnEl ? warnEl.children.length === 0 : true,
          warnText: warnWords ? warnWords.textContent : '',
          iconCount: icons.length,
          ariaLabel: saved.attrs['aria-label'] || '',
        }};
      }};
      const before = inspect();
      warn = '';
      bar.sync();
      const cleared = inspect();
      return {{ before, cleared }};
    }};

    const requestsWithWishes = buildBar(
      'Requests', 'Waiting for you', 'Waiting for you', '',
      [ui.el('div', {{ class: 'request-wishes' }}, ui.el('button', {{ type: 'button', class: 'dt-tool' }}, 'Wish calendar'))]
    );
    const requestsWithWarn = buildBar('Requests', '', 'All requests', '2 waiting for you');
    const rulesWithWarn = buildBar('Rules', '', 'All rules', '1 line needs attention');
    const accessDefault = buildBar('Access', '', 'Default view', '');

    console.log(JSON.stringify({{
      requestsWithWishes,
      requestsWithWarn,
      rulesWithWarn,
      accessDefault,
    }}));
    """
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=30)
    data = json.loads(out.stdout)

    # Requests (Waiting for you + wish controls)
    req_w = data['requestsWithWishes']['before']
    assert req_w['savedIsFirst'] is True
    assert req_w['siblingToolCount'] == 4
    assert req_w['hasRequestWishes'] is True
    assert req_w['labelText'] == 'Waiting for you'
    assert req_w['warnEmpty'] is True
    assert req_w['iconCount'] == 2

    # Requests (All requests + waiting-for-you attention badge, no wishes)
    req_warn = data['requestsWithWarn']['before']
    assert req_warn['savedIsFirst'] is True
    assert req_warn['siblingToolCount'] == 4
    assert req_warn['labelText'] == 'All requests'
    assert req_warn['warnEmpty'] is False
    assert req_warn['warnText'] == '2 waiting for you'
    assert '2 waiting for you' in req_warn['ariaLabel']

    # Rules (All rules + attention badge, and cleanly empty once cleared)
    rules_b = data['rulesWithWarn']['before']
    assert rules_b['savedIsFirst'] is True
    assert rules_b['siblingToolCount'] == 4
    assert rules_b['labelText'] == 'All rules'
    assert rules_b['warnEmpty'] is False
    assert rules_b['warnText'] == '1 line needs attention'
    assert '1 line needs attention' in rules_b['ariaLabel']
    assert data['rulesWithWarn']['cleared']['warnEmpty'] is True

    # Access (Default view + 4 sibling tools inside .panel)
    acc = data['accessDefault']['before']
    assert acc['savedIsFirst'] is True
    assert acc['siblingToolCount'] == 4
    assert acc['labelText'] == 'Default view'
    assert acc['warnEmpty'] is True
    assert acc['iconCount'] == 2
