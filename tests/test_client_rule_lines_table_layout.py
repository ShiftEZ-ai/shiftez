"""Rule detail page lines-table layout guards for 1440px/1280px fit and Check visibility."""
import json
import re
import subprocess
from pathlib import Path

from packages.contracts.rule_catalogue import RULE_CATALOGUE_V2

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
    assert 'anywhere' not in label_match.group(1), 'column headings must not split short labels like Check mid-word'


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
