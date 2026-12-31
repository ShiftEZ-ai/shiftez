"""Rule detail page lines-table layout guards for 1440px/1280px fit and Check visibility."""
import json
import re
import subprocess
from pathlib import Path

from packages.contracts.rule_catalogue import RULE_CATALOGUE_V2
from .test_client_autoschedule_live import FAKE_DOM, GLOBALS

ROOT = Path(__file__).resolve().parents[1]
APP_CSS = ROOT / 'apps/web/public/assets/app.css'
RULE_CATALOGUE_TS = ROOT / 'apps/web/src/rule_catalogue.ts'


def _strip_comments(css: str) -> str:
    return re.sub(r'/\*.*?\*/', '', css, flags=re.S)


def _rule_lines_css() -> str:
    return _strip_comments(APP_CSS.read_text(encoding='utf-8'))


def _run_node(client_modules, body: str, payload: dict | None = None):
    preamble = (
        "class FakeNode {\n"
        "  constructor(tag) {\n"
        "    this.tagName = tag.toUpperCase();\n"
        "    this.attrs = {};\n"
        "    this.children = [];\n"
        "    this.className = '';\n"
        "    this.dataset = {};\n"
        "    this.classList = { add: (...xs) => { this.className = [this.className, ...xs].filter(Boolean).join(' '); } };\n"
        "  }\n"
        "  setAttribute(k, v) { this.attrs[k] = String(v); if (k === 'class') this.className = String(v); }\n"
        "  getAttribute(k) { return this.attrs[k] ?? null; }\n"
        "  addEventListener() {}\n"
        "  append(...nodes) { this.children.push(...nodes); }\n"
        "}\n"
        "globalThis.Node = FakeNode;\n"
        "globalThis.Element = FakeNode;\n"
        "globalThis.HTMLElement = FakeNode;\n"
        "globalThis.document = {\n"
        "  cookie: '',\n"
        "  addEventListener() {},\n"
        "  querySelectorAll() { return []; },\n"
        "  createElement(tag) { return new FakeNode(tag); },\n"
        "  createTextNode(text) { return String(text); },\n"
        "};\n"
        "globalThis.window = globalThis;\n"
        "globalThis.addEventListener = () => {};\n"
        "globalThis.location = { hash: '' };\n"
        "globalThis.history = { pushState() {}, replaceState() {} };\n"
        "globalThis.matchMedia = () => ({ matches: false, addEventListener() {} });\n"
        f"const cat = await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});\n"
        f"const dom = await import({json.dumps((client_modules / 'dom.js').as_uri())});\n"
        "dom.setWeekStart(6);\n"
        "const p = JSON.parse(process.argv[1]);\n"
    )
    result = subprocess.run(
        ['node', '--input-type=module', '-e', preamble + body, json.dumps(payload or {})],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_rule_lines_table_wraps_all_non_numeric_columns_including_days_and_reach():
    css = _rule_lines_css()
    match = re.search(
        r'\[data-table=rule-line-db\]\s+\.dt-table\s+td:is\(([^)]+)\)\s*\{\s*white-space\s*:\s*normal\s*\}',
        css,
    )
    assert match, 'rule-line-db must declare a white-space:normal rule for non-numeric cells'
    cols = set(re.findall(r'\[data-col=([a-z0-9_]+)\]', match.group(1)))
    expected = {'who', 'where', 'mode', 'measure', 'days', 'valid', 'reach', 'note', 'check'}
    assert expected <= cols, f'missing wrapping columns in rule-line-db: {sorted(expected - cols)}'


def test_rule_lines_table_bounds_unbreakable_values_tags_proposed_and_group_headings():
    css = _rule_lines_css()
    assert re.search(
        r'\[data-table=rule-line-db\]\s+\.dt-table\s+td:is\([^)]*\[data-col=who\][^)]*\[data-col=where\][^)]*\[data-col=note\][^)]*\)\s*\{[^}]*overflow-wrap\s*:\s*anywhere',
        css,
    ), 'flexible rule-line-db cells must use overflow-wrap:anywhere to bound min-content sizing'
    assert re.search(
        r'\[data-table=rule-line-db\]\s+\.dt-table\s+td:is\(\[data-col=who\],\[data-col=where\]\)\s+\.pill-list>\.pill-item>:is\(\.rp,\.tag-chip\)\s*\{[^}]*overflow-wrap\s*:\s*anywhere',
        css,
    ), 'scope pills in rule-line-db must use overflow-wrap:anywhere so long unbroken names cannot widen the table'
    assert re.search(
        r'\[data-table=rule-line-db\]\s+\.dt-table\s+td:is\(\[data-col=who\],\[data-col=where\]\)\s+\.tag-chip\s+\.chip-text\s*\{[^}]*white-space\s*:\s*normal[^}]*overflow-wrap\s*:\s*anywhere',
        css,
    ), 'tag chip text inside rule-line-db must override .chip-text nowrap and wrap long tag names'
    assert re.search(
        r'\[data-table=rule-line-db\]\s+\.dt-table\s+td:is\([^)]*\[data-col=note\][^)]*\)\s+\.dt-clip\s*\{[^}]*white-space\s*:\s*normal[^}]*overflow-wrap\s*:\s*anywhere',
        css,
    ), 'plain text .dt-clip cells in rule-line-db must wrap and bound unbreakable words with overflow-wrap:anywhere'
    assert re.search(
        r'\.rc-proposed\s*\{[^}]*flex-wrap\s*:\s*wrap[^}]*max-width\s*:\s*100%',
        css,
    ), 'proposed line badges in Who must wrap instead of widening the column'
    assert re.search(
        r'\[data-table=rule-line-db\]\s+\.dt-table\s+\.dt-group-toggle>strong\s*\{[^}]*overflow-wrap\s*:\s*anywhere',
        css,
    ), 'long clinic group headings in rule-line-db must wrap inside the table width'


def test_rule_lines_table_keeps_check_reach_and_strength_badges_readable_without_overflow():
    css = _rule_lines_css()
    assert re.search(
        r'\[data-table=rule-line-db\]\s+\.dt-table\s+td:is\(\[data-col=reach\],\[data-col=check\]\)\s+:is\(\.badge,button\.rc-overlap\)\s*\{[^}]*white-space\s*:\s*normal[^}]*max-width\s*:\s*100%',
        css,
    ), 'Reach and Check badges must wrap cleanly inside their columns'
    assert re.search(
        r'\[data-table=rule-line-db\]\s+\.dt-table\s+td\[data-col=check\]\s+button\.rc-overlap\s*\{[^}]*min-height\s*:\s*var\(--target-min,24px\)',
        css,
    ), 'Check column overlap button must preserve the minimum pointer target height'
    assert re.search(
        r'\[data-table=rule-line-db\]\s+\.dt-table\s+td\[data-col\^="n_"\]\s+\.badge\.rc-level\s*\{[^}]*white-space\s*:\s*normal[^}]*max-width\s*:\s*100%',
        css,
    ), 'multi-word strength badges in number columns must be able to wrap when 13-column tables are tight'
    assert re.search(
        r'\.rule-num\s*\{[^}]*white-space\s*:\s*nowrap',
        css,
    ), '.rule-num must stay nowrap so numbers stay attached to their strength badge'
    label_match = re.search(
        r'\[data-table=rule-line-db\]\s+\.dt-table\s+\.dt-column-label\s*\{([^}]*)\}',
        css,
    )
    assert label_match and 'white-space:normal' in label_match.group(1), 'column headings must wrap at spaces'
    assert 'overflow-wrap:normal' in label_match.group(1), 'column headings must not split a word (Whe/re)'
    # The resize grip's room is the cell's own padding: a percentage width on the button is not counted in the column's
    # least width, which then ends 24 px short of the heading's longest word.
    head = re.search(r'\[data-table=rule-line-db\] \.dt-table th:has\(>\.dt-resize\):has\(>\.dt-sort\)\{([^}]*)\}', css)
    assert head and 'padding-inline-end:var(--target-min)' in head.group(1)
    # Every other table: a wrapped heading keeps whole words too, and one narrowed by hand ends in an ellipsis.
    assert '.dt-wrap>.dt-sort .dt-column-label{white-space:normal;overflow-wrap:normal}' in css
    assert '.dt-table th.dt-sized .dt-column-label{overflow:hidden;text-overflow:ellipsis;min-width:0}' in css


def test_every_rule_catalogue_v2_column_is_accounted_for_in_table_layout_css():
    css = _rule_lines_css()
    wrapped_match = re.search(
        r'\[data-table=rule-line-db\]\s+\.dt-table\s+td:is\(([^)]+)\)\s*\{\s*white-space\s*:\s*normal\s*\}',
        css,
    )
    assert wrapped_match
    wrapped_cols = set(re.findall(r'\[data-col=([a-z0-9_]+)\]', wrapped_match.group(1)))
    for entry in RULE_CATALOGUE_V2:
        cols = {'who', 'where', 'days', 'valid', 'reach', 'note', 'check'}
        if entry.get('modes') and not entry.get('measures'):
            cols.add('mode')
        if entry.get('measures') or (entry.get('default_settings') or {}).get('balance_goal'):
            cols.add('measure')
        assert cols <= wrapped_cols, f"{entry['id']} has unwrapped non-numeric columns: {sorted(cols - wrapped_cols)}"


def test_when_cell_only_keeps_atomic_day_and_time_ranges_unbroken(client_modules):
    got = _run_node(
        client_modules,
        """
        const collectNowrap = (node) => {
          if (!node || typeof node === 'string') return [];
          const own = (node.className || '').split(/\\s+/).includes('rc-days-nowrap')
            ? [node.children.join('')]
            : [];
          return [...own, ...node.children.flatMap(collectNowrap)];
        };
        const textOf = (node) => typeof node === 'string' ? node : node.children.map(textOf).join('');
        const cases = [
          'Sun–Sat',
          'Sun–Sat 08:00–16:00',
          'Sun, Mon, Tue, Wed, Thu, Fri',
          'Sun, Mon, Tue, Wed, Thu, Fri 08:00–16:00',
          'within 3 days of leave',
          'Conditions apply',
          'Sun, Thu · within 3 days of leave',
          'Sun–Sat 08:00–16:00 · within 3 days of leave',
        ];
        const out = Object.fromEntries(cases.map(s => {
          const n = cat.whenCell(s);
          return [s, { text: textOf(n), nowrap: collectNowrap(n), rootClass: n.className }];
        }));
        console.log(JSON.stringify(out));
        """,
    )
    assert got['Sun–Sat'] == {'text': 'Sun–Sat', 'nowrap': ['Sun–Sat'], 'rootClass': 'rc-days-nowrap'}
    assert got['Sun–Sat 08:00–16:00']['text'] == 'Sun–Sat 08:00–16:00'
    assert got['Sun–Sat 08:00–16:00']['nowrap'] == ['Sun–Sat', '08:00–16:00']
    assert got['Sun, Mon, Tue, Wed, Thu, Fri']['nowrap'] == []
    assert got['Sun, Mon, Tue, Wed, Thu, Fri 08:00–16:00']['nowrap'] == ['08:00–16:00']
    assert got['within 3 days of leave']['nowrap'] == []
    assert got['Conditions apply']['nowrap'] == []
    assert got['Sun, Thu · within 3 days of leave']['nowrap'] == []
    assert got['Sun–Sat 08:00–16:00 · within 3 days of leave']['nowrap'] == ['Sun–Sat', '08:00–16:00']


def test_rule_weekday_buttons_keep_full_accessible_names_when_short_labels_are_visible(
    client_modules,
):
    got = _run_node(
        client_modules,
        """
        const {daysEditor}=cat;
        const {node}=daysEditor({weekdays:[0,1,2,3,4,5,6]});
        const buttons=[...node.children].filter(x=>x.tagName==='BUTTON');
        const labels=buttons.map(x=>x.getAttribute('aria-label'));
        const text=buttons.map(x=>x.children.join(''));
        console.log(JSON.stringify(labels.map((label,i)=>({label,text:text[i]}))));
        """,
    )
    assert got == [
        {'label': 'Sunday', 'text': 'Sun'},
        {'label': 'Monday', 'text': 'Mon'},
        {'label': 'Tuesday', 'text': 'Tue'},
        {'label': 'Wednesday', 'text': 'Wed'},
        {'label': 'Thursday', 'text': 'Thu'},
        {'label': 'Friday', 'text': 'Fri'},
        {'label': 'Saturday', 'text': 'Sat'},
    ]


def test_staffing_cells_and_key_keep_date_ranges_and_status_marks_atomic():
    css = _rule_lines_css()
    rules_css = (ROOT / 'apps/web/public/assets/wb_rules.css').read_text(
        encoding='utf-8'
    )
    assert '.wr-cell-number{white-space:nowrap' in rules_css
    assert re.search(r'\.wr-sheet-key-item\{[^}]*white-space:nowrap', rules_css)


def _extract_block(css: str, pattern: str) -> str:
    match = re.search(pattern, css)
    assert match, f'missing CSS block: {pattern}'
    depth = 1
    pos = match.end()
    while pos < len(css) and depth > 0:
        depth += {'{': 1, '}': -1}.get(css[pos], 0)
        pos += 1
    assert depth == 0, f'unbalanced braces in block: {pattern}'
    return css[match.end():pos - 1]


def _css_rules(css: str) -> list[tuple[str, dict[str, str]]]:
    out = []
    for m in re.finditer(r'([^{}@]+)\{([^{}]*)\}', css):
        sel = ' '.join(m.group(1).split())
        decls = {}
        for part in m.group(2).split(';'):
            if ':' in part:
                k, v = part.split(':', 1)
                decls[k.strip().lower()] = v.strip()
        out.append((sel, decls))
    return out


def test_explained_and_pointed_table_rows_clear_tr_outline_and_tint_all_cells():
    """Table rows highlighted by an open side panel or relation must clear the shared tr outline so sticky
    leading columns and positioned editable cells cannot slice it into stray horizontal rules under non-editable
    cells, while keeping uniform cell tinting across sticky columns and a forced-colors row edge."""
    css = _rule_lines_css()
    screens = _extract_block(css, r'@layer\s+screens\s*\{')
    utilities = _extract_block(css, r'@layer\s+utilities\s*\{')
    forced = _extract_block(utilities, r'@media\s*\(\s*forced-colors\s*:\s*active\s*\)\s*\{')
    utilities_no_forced = utilities.replace(forced, '')

    screen_rules = _css_rules(screens)
    assert any(
        sel == 'tr:is(.is-explained,.is-pointed)' and decls.get('outline') in ('0', 'none')
        for sel, decls in screen_rules
    ), 'table rows with .is-explained or .is-pointed must clear outline in @layer screens'

    assert any(
        sel == 'tr:is(.is-explained,.is-pointed)>td' and decls.get('background') == 'var(--accent-soft)'
        for sel, decls in screen_rules
    ), 'plain table rows with .is-explained or .is-pointed must tint their cells'

    assert any(
        sel == '.dt-table tbody tr:is(.is-explained,.is-pointed)>td:is(*,:first-child,.dt-check+td,.dt-actions-col)'
        and decls.get('background') == 'var(--accent-soft)'
        for sel, decls in screen_rules
    ), 'dataTable rows with .is-explained or .is-pointed must tint sticky and regular cells uniformly'

    assert not any(
        sel == '.dt-table tbody tr.is-pointed>td' for sel, _ in screen_rules
    ), 'redundant lower-specificity tr.is-pointed cell rule must stay unified with the sticky-safe selector'

    # No rule outside forced-colors may add a stray outline, horizontal border or shadow to highlighted table rows.
    for sel, decls in screen_rules + _css_rules(_extract_block(css, r'@layer\s+states\s*\{')) + _css_rules(utilities_no_forced):
        if 'tr' not in sel or ('.is-explained' not in sel and '.is-pointed' not in sel):
            continue
        outline = decls.get('outline', '')
        assert outline in ('', '0', 'none'), f'unexpected outline on table row selector {sel}: {outline}'
        for prop in ('border', 'border-top', 'border-bottom', 'box-shadow'):
            assert prop not in decls, f'unexpected {prop} on table row selector {sel}: {decls[prop]}'

    # Non-table cards and list items keep their inset outline.
    assert any(
        sel == '.dt-card.is-explained,li.is-explained'
        and decls.get('outline') == '2px solid var(--accent)'
        and decls.get('outline-offset') == '-2px'
        for sel, decls in screen_rules
    ), 'cards and list items must keep their inset panel highlight outline'

    # Forced-colors preserves a visible continuous edge per cell when author backgrounds are removed.
    forced_rules = _css_rules(forced)
    assert any(
        sel == 'tr:is(.is-explained,.is-pointed)>td'
        and decls.get('border-top') == '2px solid Highlight'
        and decls.get('border-bottom') == '2px solid Highlight'
        for sel, decls in forced_rules
    ), 'forced-colors must preserve a continuous top/bottom Highlight edge on highlighted table row cells'


def test_rule_line_panel_highlight_and_key_marks_emit_only_documented_marks(client_modules):
    """Opening a rule line panel highlights rows by class only (no inline styles or unkeyed marks), and the rule
    page's key stamps every documented mark while keeping neutral scope/measure text unstamped."""
    dom_uri = (client_modules / 'dom.js').as_uri()
    cat_uri = (client_modules / 'rule_catalogue.js').as_uri()
    script = (
        GLOBALS
        + FAKE_DOM
        + "globalThis.Element = globalThis.HTMLElement = N; document.createElementNS = (_ns, t) => new N(t);\n"
        + f"const dom = await import({json.dumps(dom_uri)});\n"
        + f"const cat = await import({json.dumps(cat_uri)});\n"
        + """
        const trBroad = dom.el('tr', {'data-row': 'l1', 'data-line': 'l1'});
        const trMine = dom.el('tr', {'data-row': 'l2', 'data-line': 'l2'});
        trBroad.classList.add('is-pointed');
        dom.panelHighlight.highlight([trMine], false);

        const ctx = {
          catalogues: {
            services: [{id: 's1', name: 'Clinic A'}],
            people: [{id: 'p1', display_name: 'Dr Sample'}],
            categories: [],
            tags: [],
          },
        };
        const names = cat.namer(ctx);
        const key = cat.ruleViewKey();
        const whereClinic = cat.pills(ctx, {match: 'all', conditions: [{field: 'service_ids', op: 'any', values: ['s1']}]}, names, 'All clinics', undefined, 'Where', 1, key);
        const whereAll = cat.pills(ctx, null, names, 'All clinics', undefined, 'Where', 1, key);
        const whoPerson = cat.pills(ctx, {match: 'all', conditions: [{field: 'person_ids', op: 'any', values: ['p1']}]}, names, 'Everyone', undefined, 'Who', 2, key);
        const nums = cat.numbersNode({numbers: {max: {value: 5, level: 'mandatory'}}}, undefined, () => '', undefined, key);
        const lock = key.stamp(cat.safetyLock());
        await Promise.resolve();

        const collectLg = node => {
          const out = [];
          const walk = n => {
            if (!n || typeof n === 'string') return;
            if (n.dataset?.lg) out.push(n.dataset.lg);
            for (const c of n.kids || []) walk(c);
          };
          walk(node);
          return out;
        };
        const entries = key.root.kids.map(li => li.dataset.lgK);
        const stampedKeys = [...collectLg(whereClinic), ...collectLg(whoPerson), ...collectLg(nums), ...collectLg(lock)]
          .flatMap(v => v.split(' ').map(x => x.split(':').slice(1).join(':')));

        const rowState = {
          broadClass: trBroad.className,
          mineClass: trMine.className,
          broadStyle: trBroad.attrs.style ?? null,
          mineStyle: trMine.attrs.style ?? null,
          broadLg: trBroad.dataset.lg ?? null,
          mineLg: trMine.dataset.lg ?? null,
        };
        dom.panelHighlight.clear();
        console.log(JSON.stringify({
          rowState,
          mineAfterClear: trMine.className,
          whereAllLg: collectLg(whereAll),
          entries,
          stampedKeys,
        }));
        """
    )
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    got = json.loads(result.stdout)
    assert got['rowState'] == {
        'broadClass': 'is-pointed',
        'mineClass': 'is-explained',
        'broadStyle': None,
        'mineStyle': None,
        'broadLg': None,
        'mineLg': None,
    }
    assert 'is-explained' not in got['mineAfterClear']
    assert got['whereAllLg'] == []
    assert set(got['stampedKeys']) == set(got['entries'])
    assert {'place', 'person', 'numbers', 'mandatory', 'safety'} <= set(got['entries'])
