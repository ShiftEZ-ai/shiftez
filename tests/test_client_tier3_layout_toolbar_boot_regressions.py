"""Fast CSS and compiled-client regression tests for Tier 3 CSS/layout/toolbar/boot fixes (groups G3, G4a, G5, G7, G12b, G13, G14)."""

import json
import re
import subprocess
from pathlib import Path

import pytest

from tests.test_client_phone_saved_view_toolbar import EMPTY_STATE_DOM, _collect_rules

ROOT = Path(__file__).resolve().parents[1]
APP_CSS = ROOT / 'apps' / 'web' / 'public' / 'assets' / 'app.css'
WEB_SRC = ROOT / 'apps' / 'web' / 'src'


def _css_rules():
    return _collect_rules(APP_CSS.read_text(encoding='utf-8'))


def test_g4a_boot_slow_line_lives_in_components_after_generic_loading_rule():
    """G4a: .loading.sk-boot and .loading.sk-boot>.sk-slow must be in @layer components after .loading>.sk-slow so
    their padding and height-compensating negative bottom margin win over generic .loading rules."""
    rules = _css_rules()
    comp_rules = [(idx, sel, decls) for idx, (layer, ats, sel, decls) in enumerate(rules) if layer == 'components' and not ats]

    generic_loading_idx = next(i for i, sel, _ in comp_rules if sel == '.loading')
    generic_slow_idx = next(i for i, sel, _ in comp_rules if sel == '.loading>.sk-slow')
    boot_loading = [(i, d) for i, sel, d in comp_rules if sel == '.loading.sk-boot']
    boot_slow = [(i, d) for i, sel, d in comp_rules if sel == '.loading.sk-boot>.sk-slow']

    assert boot_loading and boot_loading[-1][0] > generic_loading_idx
    assert boot_slow and boot_slow[-1][0] > generic_slow_idx
    assert boot_slow[-1][1].get('margin') == 'var(--space-3-5) 0 calc(-1 * var(--space-9) - var(--space-0-5))'
    assert boot_slow[-1][1].get('position') is None  # stays position: static in flow

    # No stale @layer base copies of .loading.sk-boot or .loading.sk-boot>.sk-slow remain.
    base_boot = [sel for layer, _, sel, _ in rules if layer == 'base' and '.sk-boot' in sel]
    assert not base_boot, base_boot


def test_g5_g7_g12b_g13_css_guards():
    """Guards for G5 (sticky notifications th, resize clearance, dock 360px, stacked auto-panel), G7 (pg-chip focus ring,
    tag-chip ellipsis), G12b (Requests collection container), G3-1b (phone planner bar), and G13-1 (disabled cursor/icon)."""
    css = APP_CSS.read_text(encoding='utf-8')
    rules = _css_rules()

    # G5-1: Non-vertically-scrolling page tables (.dn-table and [data-scroll=page]) do not trap sticky top headers.
    assert '.dn-panel>.table-scroll>.dn-table th{position:relative;top:auto}' in css
    assert '.dt[data-scroll=page] .dt-table th{top:auto}' in css

    # G5-5: The heading's button never covers the 24px .dt-resize handle. The room is the cell's own padding, which a
    # column's least width counts; a width on the button is not counted, and headings then broke inside words (issue 4407).
    util_rules = [(sel, decls) for layer, _, sel, decls in rules if layer == 'utilities']
    heading = '[data-table=rule-line-db] .dt-table th:has(>.dt-resize)'
    cell = [d for sel, d in util_rules if sel == heading + ':has(>.dt-sort)']
    assert cell and cell[-1].get('padding-inline-end') == 'var(--target-min)', cell
    sort = [d for sel, d in util_rules if sel == heading + '>.dt-sort']
    assert sort and not any('width' in d for d in sort), sort
    assert sort[-1].get('display') == 'flex'  # Right-aligned numeric headers must leave the same space.
    assert any(sel == '.dt-resize' and d.get('width') == 'var(--target-min)' for sel, d in util_rules)

    # G5-6: .shell>.dock-panel clamps via % grid track instead of 100vw so the page beside keeps 360px even with a gutter.
    assert '100vw - var(--rail-w) - 360px' not in css
    assert '100vw - var(--nav-w) - 360px' not in css
    for nav, token in (('', '--rail-w'), ('[data-nav=pinned]', '--nav-w')):
        tracks = [d['grid-template-columns'] for _, ats, sel, d in rules
                  if sel == f'.shell{nav}:has(>.dock-panel)' and '@media(min-width:901px)' in ats]
        assert tracks == [f'var({token}) minmax(360px,1fr) min(var(--panel-w,560px),calc(100% - var({token}) - 360px))']
    dock = [d for _, ats, sel, d in rules if sel == '.shell>.dock-panel' and 'width' in d and '@media(max-width:900px)' not in ats]
    assert dock and all(d['width'] == '100%' and d.get('max-width') == '100%' for d in dock), dock

    # G5-8: Stacked mid-width auto-panel keeps max-height:70vh instead of the 50% cap for wk-panel/rk-panel.
    mid_rules = [
        (sel, decls)
        for _, ats, sel, decls in rules
        if any('min-width:721px' in a and 'max-width:1100px' in a for a in ats)
    ]
    auto_mid = [d for sel, d in mid_rules if '.auto-panel' in sel]
    assert auto_mid and auto_mid[-1].get('max-height') == '70vh', auto_mid

    # G3-1b: Narrow phone topbar.has-planner tightens outer padding and column gap so row 2 stays one compact row at 390px,
    # and phone Schedule sheets reserve --planner-toolbar-height so View settings stays clickable above open sheets.
    narrow_bar = [
        d for _, ats, sel, d in rules
        if any('work' in a and 'max-width:480px' in a for a in ats) and sel == '.topbar.has-planner'
    ]
    assert narrow_bar and narrow_bar[-1].get('column-gap') == 'var(--space-1)', narrow_bar
    phone_sheets = [
        (sel, d) for _, ats, sel, d in rules
        if any('max-width:720px' in a for a in ats) and sel in ('.page-planner .side-panel', '.page-planner .wk-panel', '.page-planner .auto-panel')
    ]
    assert any(sel == '.page-planner .side-panel' and '--planner-toolbar-height' in d.get('max-height', '') for sel, d in phone_sheets), phone_sheets
    assert any(sel == '.page-planner .wk-panel' and '--planner-toolbar-height' in d.get('max-height', '') for sel, d in phone_sheets), phone_sheets
    app_src = (WEB_SRC / 'app.ts').read_text(encoding='utf-8')
    assert "compact(formButton('Add session'" in app_src and "compact(formButton('New rota'" in app_src

    # G12b: Requests .table-scroll participates in both `collection` and `requests-table` container queries.
    assert '.requests .table-scroll{container:collection requests-table/inline-size}' in css

    # G13-1: Disabled controls set cursor:not-allowed and icon color:inherit in @layer states; busy keeps cursor:progress.
    state_rules = [(sel, decls) for layer, ats, sel, decls in rules if layer == 'states' and not ats]
    disabled_cursor = [d for sel, d in state_rules if ':disabled' in sel and 'cursor' in d]
    assert any(d.get('cursor') == 'not-allowed' for d in disabled_cursor), disabled_cursor
    assert any(d.get('cursor') == 'progress' and '[aria-busy=true]' in sel for sel, d in state_rules), state_rules
    assert any('>.icon' in sel and d.get('color') == 'inherit' for sel, d in state_rules), state_rules

    # G7-1: .pg-chip draws its focus ring inset (-2px) so .ppl overflow:hidden never clips it at 320px.
    inner_ring = [sel for _, _, sel, decls in rules if decls.get('outline-offset') == '-2px' and '.pg-chip' in sel]
    assert inner_ring, 'Expected .pg-chip in inset focus-visible outline-offset:-2px rule'

    # G7-2: .tag-chip inside .pill-list clips with ellipsis rather than overflowing its narrow cap.
    assert '.pill-list>.pill-item>.tag-chip{overflow:hidden;text-overflow:ellipsis}' in css
    assert '.pill-list>.pill-item>.tag-chip>bdi{min-width:0;overflow:hidden;text-overflow:ellipsis}' in css


def test_g5_2_planner_week_rollup_inside_sticky_rowhead_in():
    """G5-2: rollUp() issue mark sits inside div.wk-rowhead-in so sticky row headers are never covered by a sibling mark."""
    src = (WEB_SRC / 'planner_week.ts').read_text(encoding='utf-8')
    match = re.search(r"el\('div',\{class:'wk-rowhead-in'\},([\s\S]*?)\)\);", src)
    assert match, 'Expected .wk-rowhead-in builder in planner_week.ts'
    assert 'rollUp(' in match.group(1)


def test_g3_g7_g13_g14_compiled_client_regressions(client_modules):
    """Compiled-client checks for G3 (unified DESIGN.md slot order on phone and desktop), G7-2 (tagChip .chip-text + data-ctip),
    G13-2 (As of alone does not pop open .dt-filtered), and G14 (captureDocument overrides inline sticky styles and restores them)."""
    table_view_url = json.dumps((client_modules / 'table_view.js').as_uri())
    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    capture_url = json.dumps((client_modules / 'feedback_capture.js').as_uri())

    script = EMPTY_STATE_DOM + f"""
    globalThis.MutationObserver = class {{ observe() {{}} disconnect() {{}} }};
    globalThis.fetch = async () => ({{
      ok: true, status: 200,
      headers: new Headers({{'content-type': 'application/json'}}),
      text: async () => JSON.stringify({{views: []}}),
    }});
    const ui = await import({dom_url});
    const tv = await import({table_view_url});
    const fc = await import({capture_url});

    const slotsOf = bar => bar.children.map(n => n.attrs?.['data-toolbar-slot'] || '').filter(Boolean);

    // 1. G3: Phone and desktop DOM slot order both follow canonical DESIGN.md sequence (zero CSS order overrides).
    setPhoneMode(true);
    const schedPhone = tv.collectionToolbar({{
      label: 'Schedule',
      key: 'schedule-phone',
      period: [ui.el('div', {{class: 'wk-nav'}})],
      search: {{value: '', label: 'Search sessions', onInput: () => {{}}}},
      filter: {{count: () => 0, clear: () => {{}}, build: () => {{}}}},
      group: {{options: [{{key: 'service', label: 'Clinic'}}], value: () => '', set: () => {{}}}},
      sort: {{options: [{{key: 'type', label: 'Duty'}}], value: () => null, set: () => {{}}}},
      view: {{build: () => {{}}}},
      saved: {{name: () => '', dirty: () => false, items: () => []}},
    }});
    const phoneSlots = slotsOf(schedPhone.root);

    // Desktop DOM slot order keeps saved -> period -> search -> filter -> group -> sort -> view -> filtered.
    setPhoneMode(false);
    const schedDesk = tv.collectionToolbar({{
      label: 'Schedule',
      key: 'schedule-desk',
      period: [ui.el('div', {{class: 'wk-nav'}})],
      search: {{value: '', label: 'Search sessions', onInput: () => {{}}}},
      filter: {{count: () => 0, clear: () => {{}}, build: () => {{}}}},
      group: {{options: [{{key: 'service', label: 'Clinic'}}], value: () => '', set: () => {{}}}},
      sort: {{options: [{{key: 'type', label: 'Duty'}}], value: () => null, set: () => {{}}}},
      view: {{build: () => {{}}}},
      saved: {{name: () => '', dirty: () => false, items: () => []}},
    }});
    const deskSlots = slotsOf(schedDesk.root);

    // 2. G13-2: As-of alone does not open .dt-filtered, while a real filter chip still shows in .dt-filtered.
    let activeList = [{{name: 'As of', value: 'as of 1 Sep 2026', remove: () => {{}}}}];
    const asOfBar = tv.collectionToolbar({{
      label: 'People',
      filter: {{count: () => 0, clear: () => {{}}, build: () => {{}}, active: () => activeList}},
    }});
    asOfBar.shown(10, 10, ['person', 'people']);
    const stripHiddenAsOfOnly = Boolean(asOfBar.strip.hidden);
    const filterLabelAsOfOnly = asOfBar.root.querySelector('.dt-tool')?.querySelector('.dt-tool-label')?.textContent || '';

    activeList = [
      {{name: 'As of', value: 'as of 1 Sep 2026', remove: () => {{}}}},
      {{name: 'Status', value: 'Problem', remove: () => {{}}}},
    ];
    asOfBar.sync();
    const stripHiddenWithStatus = Boolean(asOfBar.strip.hidden);
    const chipTexts = asOfBar.strip.all().filter(n => n.classList.contains('dt-chip')).map(n => n.textContent.trim());

    // 3. G7-2: tagChip wraps text in .chip-text and exposes data-ctip for truncated tooltip access.
    const chip = ui.tagChip('Demo independent practice');
    const tagChipInfo = {{
      ctip: chip.attrs['data-ctip'] || '',
      hasChipText: Boolean(chip.querySelector('.chip-text')),
      text: chip.textContent.trim(),
    }};

    // 4. G14: snapshot() overrides inline sticky styles during measurement and restores original inline values.
    const makeStyle = (init = {{}}) => {{
      const map = new Map(Object.entries(init).map(([k, v]) => [k, Array.isArray(v) ? v : [v, '']]));
      return {{
        setProperty(k, v, pr = '') {{ map.set(k, [String(v), String(pr || '')]); }},
        getPropertyValue(k) {{ return map.has(k) ? map.get(k)[0] : ''; }},
        getPropertyPriority(k) {{ return map.has(k) ? map.get(k)[1] : ''; }},
        removeProperty(k) {{ map.delete(k); }},
        dump() {{ return Object.fromEntries([...map.entries()].map(([k, [v, pr]]) => [k, pr ? `${{v}} !${{pr}}` : v])); }},
      }};
    }};
    const ElemProto = Object.getPrototypeOf(document.body);
    const ElemCtor = ElemProto.constructor;
    globalThis.HTMLElement = ElemCtor;
    globalThis.HTMLAnchorElement = class extends ElemCtor {{}};
    globalThis.HTMLDialogElement = class extends ElemCtor {{}};
    globalThis.HTMLInputElement = class extends ElemCtor {{}};
    globalThis.HTMLTextAreaElement = class extends ElemCtor {{}};
    globalThis.HTMLSelectElement = class extends ElemCtor {{}};
    ElemProto.hasChildNodes = function () {{ return this.children.length > 0; }};
    Object.defineProperty(ElemProto, 'childNodes', {{ configurable: true, get() {{ return this.children; }} }});
    ElemProto.nodeType = 1;
    const origCreate = document.createElement.bind(document);
    const attachDom = node => {{
      node.style = makeStyle();
      node.matches = () => false;
      node.cloneNode = () => {{
        const c = attachDom(origCreate(node.tagName.toLowerCase()));
        c.attrs = {{ ...node.attrs }};
        return c;
      }};
      return node;
    }};
    document.createElement = tag => attachDom(origCreate(tag));
    attachDom(document.body);
    attachDom(document.documentElement);
    document.documentElement.clientWidth = 1000;
    const stickyEl = document.createElement('div');
    stickyEl.attrs.id = 'sticky-probe';
    stickyEl.style = makeStyle({{ position: 'sticky', top: '0px' }});
    stickyEl.getBoundingClientRect = () => {{
      const isUnstuck = stickyEl.style.getPropertyValue('position') === 'relative'
        && stickyEl.style.getPropertyPriority('position') === 'important';
      return {{ left: 0, top: isUnstuck ? 40 : 0, right: 200, bottom: isUnstuck ? 80 : 40, width: 200, height: 40 }};
    }};
    document.body.replaceChildren(stickyEl);
    document.body.getBoundingClientRect = () => ({{ left: 0, top: 0, right: 1000, bottom: 800, width: 1000, height: 800 }});
    globalThis.innerWidth = 1000;
    globalThis.innerHeight = 800;
    globalThis.scrollX = 0;
    globalThis.scrollY = 0;
    globalThis.getComputedStyle = el => ({{
      display: 'block',
      visibility: 'visible',
      opacity: '1',
      position: el === stickyEl ? el.style.getPropertyValue('position') || 'static' : 'static',
      overflowX: 'visible',
      overflowY: 'visible',
    }});
    const captured = fc.snapshot();
    const copiedSticky = captured.root.all().find(n => n.attrs?.id === 'sticky-probe');
    const captureInfo = {{
      copiedTop: copiedSticky?.style?.getPropertyValue('top') || '',
      copiedPos: copiedSticky?.style?.getPropertyValue('position') || '',
      restoredInline: stickyEl.style.dump(),
      stillUnstickClass: stickyEl.classList.contains('fb-unstick'),
    }};

    console.log(JSON.stringify({{
      phoneSlots,
      deskSlots,
      stripHiddenAsOfOnly,
      filterLabelAsOfOnly,
      stripHiddenWithStatus,
      chipTexts,
      tagChipInfo,
      captureInfo,
    }}));
    process.exit(0);
    """
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=30)
    data = json.loads(out.stdout)

    assert data['phoneSlots'] == ['saved', 'period', 'search', 'filter', 'group', 'sort', 'view', 'filtered']
    assert data['deskSlots'] == ['saved', 'period', 'search', 'filter', 'group', 'sort', 'view', 'filtered']
    assert data['stripHiddenAsOfOnly'] is True
    assert data['filterLabelAsOfOnly'] == 'Filter: as of 1 Sep 2026'
    assert data['stripHiddenWithStatus'] is False
    assert data['chipTexts'] == ['Status:Problem']
    assert data['tagChipInfo'] == {
        'ctip': 'Demo independent practice',
        'hasChipText': True,
        'text': 'Demo independent practice',
    }
    assert data['captureInfo'] == {
        'copiedTop': '-40px',
        'copiedPos': 'relative',
        'restoredInline': {'position': 'sticky', 'top': '0px'},
        'stillUnstickClass': False,
    }
