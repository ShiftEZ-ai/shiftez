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

from tests.test_client_empty_state_actions import EMPTY_STATE_DOM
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


def test_phone_fix_list_and_crowded_planner_saved_view_toolbar_rules():
    """Fix list never hides Saved view on phone; crowded planner toolbars degrade Saved view to a 44 px icon button
    with its accessible name rather than cutting its label, while compact staff toolbars and desktop layouts stay intact."""
    rules = _collect_rules(APP_CSS_PATH.read_text(encoding='utf-8'))

    # Fix list must never hide .dt-saved or override .dt-glyph / .dt-search-wrap ordering on phone.
    for _, _, sel, decls in rules:
        if '.fix-page' in sel and '.dt-saved' in sel:
            assert decls.get('display') != 'none', (sel, decls)
        if '.fix-page' in sel and '.dt-toolbar' in sel:
            assert '.dt-glyph' not in sel, (sel, decls)
            assert '.dt-search-wrap' not in sel, (sel, decls)

    phone_screens = [
        (sel, decls)
        for layer, ats, sel, decls in rules
        if layer == 'screens' and '@media(max-width:720px)' in ats
    ]
    crowded_bases = (
        '.dt-toolbar.planner-toolbar:has(>.dt-saved ~ .dt-tool ~ .dt-tool ~ .dt-tool ~ .dt-tool)'
        '>.dt-saved:not(:has(>.dt-view-warn:not(:empty)))',
        '.dt-toolbar.planner-toolbar:has(>.dt-saved ~ .dt-tool ~ .dt-tool ~ .dt-tool):has(>.add-session)'
        '>.dt-saved:not(:has(>.dt-view-warn:not(:empty)))',
    )

    # Crowded planner .dt-saved degrades to a centred 44 px square icon button on row 1 (still order: -2 first).
    button_rules = {sel: decls for sel, decls in phone_screens if sel in crowded_bases}
    assert set(crowded_bases) <= set(button_rules), (crowded_bases, button_rules)
    for base in crowded_bases:
        decls = button_rules[base]
        assert decls.get('flex') == 'none', (base, decls)
        assert decls.get('width') == 'var(--target)', (base, decls)
        assert decls.get('padding') == '0', (base, decls)
        assert decls.get('gap') == '0', (base, decls)
        assert decls.get('justify-content') == 'center', (base, decls)
        assert decls.get('position') == 'relative', (base, decls)

        # Label stays in the DOM for screen readers and accessible name (visually hidden, never display:none or cut).
        label_matches = [d for sel, d in phone_screens if sel == f'{base}>.dt-tool-label']
        assert label_matches, f'expected sr-only label rule for {base}'
        lbl = label_matches[-1]
        assert lbl.get('position') == 'absolute' and lbl.get('width') == '1px' and lbl.get('height') == '1px', lbl
        assert lbl.get('clip-path') == 'inset(50%)' and lbl.get('display') != 'none', lbl

        # Trailing chevron hides so the single layers icon sits dead-centre inside the 44 px square.
        chevron_matches = [d for sel, d in phone_screens if sel == f'{base}>.icon:last-child']
        assert chevron_matches and chevron_matches[-1].get('display') == 'none', chevron_matches

        # Active non-default view keeps a shape indicator dot (not colour alone) without shifting the icon.
        active_sel = base.replace('>.dt-saved:', '>.dt-saved.on:') + ':has(>.dt-dirty:empty)::after'
        dot_matches = [d for sel, d in phone_screens if sel == active_sel]
        assert dot_matches and dot_matches[-1].get('border-radius') == '50%' and dot_matches[-1].get('background') == 'currentColor', dot_matches

    # Forced-colors support keeps the active planner Saved view indicator dot visible in high-contrast themes.
    forced_dot = [
        decls for _, ats, sel, decls in rules
        if '@media(forced-colors:active)' in ats
        and '.dt-toolbar.planner-toolbar>.dt-saved.on:not(:has(>.dt-view-warn:not(:empty))):has(>.dt-dirty:empty)::after' in sel
        and decls.get('forced-color-adjust') == 'none'
    ]
    assert forced_dot, 'expected forced-colors rule for active compact planner Saved view dot'

    # Desktop (> 720 px) never collapses .dt-saved>.dt-tool-label.
    for _, ats, sel, decls in rules:
        if '.dt-saved' in sel and ':not(.dt-saved)' not in sel and '.dt-tool-label' in sel and '@media(max-width:720px)' not in ats:
            assert decls.get('clip-path') != 'inset(50%)' and decls.get('display') != 'none', (ats, sel, decls)


def test_compiled_people_pinned_fix_list_and_planner_keep_saved_view_first(client_modules):
    """Compiled People (phone pinned Where is everyone + desktop), Fix list, and Schedule (planner) toolbars all emit
    Saved view as the first toolbar control with full accessible name and tooltip."""
    table_view_url = json.dumps((client_modules / 'table_view.js').as_uri())
    fix_list_url = json.dumps((client_modules / 'fix_list.js').as_uri())
    dom_helper_url = json.dumps((client_modules / 'dom.js').as_uri())

    script = EMPTY_STATE_DOM + f"""
    globalThis.MutationObserver = class {{ observe() {{}} disconnect() {{}} }};
    globalThis.fetch = async () => ({{
      ok: true, status: 200,
      headers: new Headers({{'content-type': 'application/json'}}),
      text: async () => JSON.stringify({{views: []}}),
    }});
    const ui = await import({dom_helper_url});
    const tv = await import({table_view_url});
    const fl = await import({fix_list_url});

    const inspectBar = (barRoot) => {{
      const kids = barRoot.children;
      const first = kids[0];
      const firstClasses = (first?.attrs?.class || '').split(/\\s+/);
      const siblingTools = kids.slice(1).filter(n => (n.attrs?.class || '').split(/\\s+/).includes('dt-tool'));
      const labelEl = first?.querySelector?.('.dt-tool-label');
      const dirtyEl = first?.querySelector?.('.dt-dirty');
      const warnEl = first?.querySelector?.('.dt-view-warn');
      return {{
        firstIsSaved: firstClasses.includes('dt-saved') && firstClasses.includes('dt-tool'),
        isOn: firstClasses.includes('on'),
        label: labelEl ? labelEl.textContent : '',
        ariaLabel: first?.attrs?.['aria-label'] || '',
        tip: first?.dataset?.tip || first?.attrs?.['data-tip'] || '',
        dirty: dirtyEl ? dirtyEl.textContent : '',
        warnEmpty: warnEl ? warnEl.children.length === 0 : true,
        siblingToolLabels: siblingTools.map(n => n.attrs?.['aria-label'] || ''),
        hasAddSession: kids.some(n => (n.attrs?.class || '').split(/\\s+/).includes('add-session')),
      }};
    }};

    // 1. People on phone: pinned "Where is everyone" timeline keeps Saved view first, ahead of Filter/Group/Sort/View.
    setPhoneMode(true);
    const peopleRows = [
      {{id: 'p1', name: 'Alex Taylor', rank: 'Consultant', status: 'Active'}},
      {{id: 'p2', name: 'Sam Patel', rank: 'Registrar', status: 'Active'}},
    ];
    const peoplePresets = [
      {{label: 'Where is everyone', definition: {{layout: 'timeline', group: 'rank', filters: {{status: ['Active']}}, timeline: {{one_line: true, zoom: 'year', bar_label: 'short', hidden: ['short'], density: 'comfortable'}}}}}},
      {{label: 'Active staff by rank', definition: {{layout: 'table', group: 'rank', filters: {{status: ['Active']}}}}}},
    ];
    const peoplePhone = tv.dataTable({{
      id: 'people',
      noun: ['person', 'people'],
      rows: peopleRows,
      rowId: r => r.id,
      pinned: 'Where is everyone',
      presets: peoplePresets,
      timeline: {{draw: () => ui.el('div', {{class: 'tl-stub'}}), layers: () => []}},
      columns: [
        {{key: 'name', label: 'Person', text: r => r.name, sort: r => r.name, cell: r => r.name}},
        {{key: 'rank', label: 'Rank', text: r => r.rank, facet: r => r.rank, cell: r => r.rank}},
        {{key: 'status', label: 'Status', text: r => r.status, facet: r => r.status, cell: r => r.status}},
      ],
      defaults: {{filters: {{status: ['Active']}}}},
    }});
    document.body.appendChild(peoplePhone.root);
    const peoplePhoneBar = peoplePhone.root.querySelector('.dt-toolbar');
    const peoplePhoneInfo = inspectBar(peoplePhoneBar);
    // Open the Saved views menu on pinned People: built-in stays scoped to Where is everyone, never desktop table presets.
    peoplePhoneBar.children[0].click();
    const savedMenu = document.body.querySelector('.dt-saved-menu');
    const pinnedMenuItems = (savedMenu ? savedMenu.all() : [])
      .filter(n => String(n.attrs?.role || '').startsWith('menuitem'))
      .map(n => ({{
        text: n.textContent.trim(),
        checked: n.attrs?.['aria-checked'] || null,
      }}));

    // 2. People on desktop: unpinned keeps Saved view first with Default view.
    setPhoneMode(false);
    const peopleDesk = tv.dataTable({{
      id: 'people-desk',
      noun: ['person', 'people'],
      rows: peopleRows,
      rowId: r => r.id,
      presets: peoplePresets,
      timeline: {{draw: () => ui.el('div', {{class: 'tl-stub'}}), layers: () => []}},
      columns: [
        {{key: 'name', label: 'Person', text: r => r.name, sort: r => r.name, cell: r => r.name}},
        {{key: 'rank', label: 'Rank', text: r => r.rank, facet: r => r.rank, cell: r => r.rank}},
      ],
    }});
    const peopleDeskInfo = inspectBar(peopleDesk.root.querySelector('.dt-toolbar'));

    // 3. Fix list page: Saved view is emitted first ahead of Filter, Group, Sort.
    setPhoneMode(true);
    const fixHost = document.createElement('div');
    document.body.appendChild(fixHost);
    await fl.fixListPage(fixHost, 'w1', {{
      step: 'submit',
      read: async () => ({{
        workspace_id: 'w1', revision: 1, fingerprint: 'fp1',
        summary: {{must: 1, could: 0, score: 80, uncapped_score: 80, places_filled: 3, places_total: 4, places_open: 1,
          checks_must: 1, checks_could: 0, fairness_checks: 0, acknowledged: 0, submit_blocked: true, checked_at: '2026-10-04T09:00:00Z'}},
        causes: [],
      }}),
      checks: () => {{}},
      fields: [{{key: 'category_ids', label: 'Rank', choices: [{{value: 'c1', label: 'Consultant'}}]}}],
    }});
    const fixInfo = inspectBar(fixHost.querySelector('.fix-page > .dt-toolbar'));

    // 4. Schedule (planner): Saved view is first ahead of Filter, Group, Sort, View settings, and Add session,
    // and retains full accessible name & tooltip across default, preset, and dirty states.
    let activePlannerView = '';
    let plannerDirty = false;
    const plannerBar = tv.collectionToolbar({{
      label: 'Schedule',
      key: 'schedule',
      scope: [ui.el('div', {{class: 'wk-nav'}}), ui.el('span', {{class: 'grow'}})],
      search: {{value: '', label: 'Search sessions', placeholder: 'Search', onInput: () => {{}}}},
      filter: {{count: () => 0, clear: () => {{}}, build: () => {{}}}},
      group: {{options: [{{key: 'service', label: 'Clinic'}}], value: () => 'service', set: () => {{}}}},
      sort: {{options: [{{key: 'type', label: 'Duty type'}}], value: () => null, set: () => {{}}}},
      view: {{build: () => {{}}}},
      saved: {{name: () => activePlannerView, dirty: () => plannerDirty, items: () => []}},
      actions: [ui.el('button', {{type: 'button', class: 'button primary add-session', 'aria-label': 'Add session'}}, 'Add session')],
    }});
    plannerBar.root.classList.add('planner-toolbar', 'planner-options');
    const plannerDefault = inspectBar(plannerBar.root);
    activePlannerView = 'Compact weekly wall';
    plannerDirty = true;
    plannerBar.sync();
    const plannerPresetDirty = inspectBar(plannerBar.root);

    console.log(JSON.stringify({{
      peoplePhoneInfo,
      pinnedMenuItems,
      peopleDeskInfo,
      fixInfo,
      plannerDefault,
      plannerPresetDirty,
    }}));
    process.exit(0);
    """
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=30)
    data = json.loads(out.stdout)

    # People on phone (pinned Where is everyone)
    pp = data['peoplePhoneInfo']
    assert pp['firstIsSaved'] is True
    assert pp['isOn'] is False
    assert pp['label'] == 'Where is everyone'
    assert pp['ariaLabel'] == 'Saved views: Where is everyone'
    assert pp['tip'] == 'Saved views: Where is everyone'
    assert len(pp['siblingToolLabels']) == 4
    assert pp['siblingToolLabels'][0].startswith('Filter')
    menu_texts = [item['text'] for item in data['pinnedMenuItems']]
    assert any('Where is everyone' in item['text'] and item['checked'] == 'true' for item in data['pinnedMenuItems']), data['pinnedMenuItems']
    assert not any('Active staff by rank' in t for t in menu_texts), data['pinnedMenuItems']

    # People on desktop (unpinned)
    pd = data['peopleDeskInfo']
    assert pd['firstIsSaved'] is True
    assert pd['label'] == 'Default view'
    assert pd['ariaLabel'] == 'Saved views'
    assert pd['tip'] == 'Saved views: Default view'

    # Fix list
    fx = data['fixInfo']
    assert fx['firstIsSaved'] is True
    assert fx['label'] == 'Fix list'
    assert fx['ariaLabel'] == 'Saved views: Fix list'
    assert fx['tip'] == 'Saved views: Fix list'
    assert [s.split(':')[0] for s in fx['siblingToolLabels']] == ['Filter', 'Group', 'Sort']

    # Schedule (planner)
    pl = data['plannerDefault']
    assert pl['firstIsSaved'] is True
    assert pl['isOn'] is False
    assert pl['label'] == 'Default view'
    assert pl['ariaLabel'] == 'Saved views'
    assert pl['tip'] == 'Saved views: Default view'
    assert len(pl['siblingToolLabels']) == 4
    assert pl['hasAddSession'] is True

    pl_dirty = data['plannerPresetDirty']
    assert pl_dirty['firstIsSaved'] is True
    assert pl_dirty['isOn'] is True
    assert pl_dirty['label'] == 'Compact weekly wall'
    assert pl_dirty['ariaLabel'] == 'Saved views: Compact weekly wall (changed)'
    assert pl_dirty['tip'] == 'Saved views: Compact weekly wall (changed)'
    assert pl_dirty['dirty'] == '•'
