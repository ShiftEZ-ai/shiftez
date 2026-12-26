"""Compiled-client and CSS guards for Rules Needs attention mid-width layout, single-line pill caps, and stacked ARIA roles."""
import json
import re
import subprocess
from pathlib import Path

from .test_client_rules_checkbox_reason import PREAMBLE

ROOT = Path(__file__).resolve().parents[1]
APP_CSS = ROOT / 'apps/web/public/assets/app.css'
ATTENTION_BROWSER_TEST = ROOT / 'tests/test_browser_audit_attention_layout.py'


def _strip_comments(css: str) -> str:
    return re.sub(r'/\*.*?\*/', '', css, flags=re.S)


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


def _run_node(client_modules, body: str):
    dom_module_url = (client_modules / 'dom.js').as_uri()
    tree_module_url = (client_modules / 'rules_tree.js').as_uri()
    catalogue_module_url = (client_modules / 'rule_catalogue.js').as_uri()
    generated_module_url = (client_modules / 'generated_tables.js').as_uri()
    script = (
        PREAMBLE
        + f"const ui = await import({json.dumps(dom_module_url)});\n"
        + f"const tree = await import({json.dumps(tree_module_url)});\n"
        + f"const cat = await import({json.dumps(catalogue_module_url)});\n"
        + f"const gen = await import({json.dumps(generated_module_url)});\n"
        + "ui.setWeekStart(0, 'UTC');\n"
        + body
        + "\nprocess.exit(0);\n"
    )
    proc = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_needs_attention_table_emits_explicit_aria_roles_and_proposed_table_uses_shared_pill_lists(client_modules):
    """Stacked phone/mid-width block tables keep VoiceOver/WebKit table semantics via explicit ARIA roles for both
    editable and read-only views, and both Needs attention and proposed-change tables emit unwrapped shared pill lists."""
    got = _run_node(
        client_modules,
        r"""
        const tpl = gen.RULE_CATALOGUE_V2.find(e => e.id === 'workload_limit');
        const lineA = {
          id: 'line-a',
          who: { match: 'all', conditions: [{ field: 'person_ids', op: 'any', values: ['p-1', 'p-2'] }] },
          where: { match: 'all', conditions: [{ field: 'service_ids', op: 'any', values: ['s-1', 's-2'] }] },
          numbers: { max: { value: 4, level: 'mandatory' } },
          weekdays: [0, 1, 2, 3, 4, 5, 6],
          ends_on: '2026-10-18',
          settings: {},
        };
        const lineB = {
          ...lineA,
          id: 'line-b',
          who: { match: 'all', conditions: [{ field: 'tags', op: 'any', values: ['tag-1'] }] },
          numbers: { max: { value: 5, level: 'mandatory' } },
        };
        const entry = {
          ...tpl,
          catalogue_version: 2,
          rule: {
            id: 'pol-1',
            revision: 1,
            status: 'active',
            definition: { rule: { kind: 'catalogue', on: true, settings: {}, lines: [lineA] } },
          },
          proposed: null,
          reach: { 'line-a': 2 },
          people: 2,
          overlaps: 0,
        };
        const issue = {
          id: 'ending:pol-1:line-a',
          kind: 'ending',
          rule_id: 'pol-1',
          catalogue_id: tpl.id,
          lines: [0],
          line_ids: ['line-a'],
          people: 2,
          facts: { last_day: '2026-10-17', days: 13 },
          fixes: [{ kind: 'acknowledge', recommended: true, ops: [] }],
          fingerprint: 'fp-1',
          acknowledged: null,
        };
        const data = {
          day: '2026-10-04',
          catalogue_version: 2,
          families: [{ id: tpl.family, name: 'Workload' }],
          entries: [entry],
          attention: [issue],
          attention_counts: { rules: 1, lines: 1 },
        };

        const renderRoles = (id, role, canEdit) => {
          localStorage.setItem(`rota.rules.tree.${id}.dept-1`, JSON.stringify({
            mode: 'attention', q: '', filters: {}, conditions: null, group: 'kind',
            sort: null, then_sort: [], open: [], wrap: [], hidden: [], order: [], widths: {},
            question_default: true,
          }));
          const ctx = {
            me: {
              identity_id: id,
              roles: [role],
              catalogue_version: 2,
              organisation: { id: 'org-1', week_start: 0, timezone: 'UTC' },
              department: { id: 'dept-1', display_settings: { rule_catalogue: true } },
            },
            catalogues: {
              people: [{ id: 'p-1', display_name: 'Staff 01' }, { id: 'p-2', display_name: 'Staff 02' }],
              services: [{ id: 's-1', name: 'Clinic A Long Continuity Name' }, { id: 's-2', name: 'Clinic B' }],
              tags: [{ id: 'tag-1', name: 'Tag Alpha' }],
              policies: [], exceptions: [], locations: [], assignment_types: [], categories: [], memberships: [],
            },
            permits: (...k) => k.some(x => ui.hasAccess([role], x)),
            refresh: async () => {},
            navigate() {},
            ready: async () => {},
          };
          const host = ui.el('div', {});
          body.append(host);
          tree.rulesDatabase(ctx, host, data, { navigate() {} }, canEdit, async () => {});
          const table = host.querySelector('table.rt-issues');
          const thead = table.querySelector('thead');
          const tbody = table.querySelector('tbody');
          const checkHead = thead.querySelector('th.dt-check');
          const dataHeads = thead.querySelectorAll('th[data-col]');
          const rows = table.querySelectorAll('tr');
          const bodyCells = tbody.querySelectorAll('td');
          const wrappedCells = table.querySelectorAll('.dt-wrap');
          const issuePills = table.querySelectorAll('.rt-iline .pill-list > .pill-item > .rp');
          return {
            tableRole: table.getAttribute('role'),
            theadRole: thead.getAttribute('role'),
            tbodyRole: tbody.getAttribute('role'),
            checkHeadRole: checkHead.getAttribute('role'),
            checkHeadLabel: checkHead.getAttribute('aria-label'),
            dataHeadRoles: dataHeads.map(n => n.getAttribute('role')),
            rowRoles: rows.map(n => n.getAttribute('role')),
            cellRoles: bodyCells.map(n => n.getAttribute('role')),
            wrappedCount: wrappedCells.length,
            issuePillCount: issuePills.length,
          };
        };

        const editable = renderRoles('coord-1', 'coordinator', true);
        const readonly = renderRoles('audit-1', 'auditor', false);

        const propCtx = {
          catalogues: {
            people: [{ id: 'p-1', display_name: 'Staff 01' }, { id: 'p-2', display_name: 'Staff 02' }],
            services: [{ id: 's-1', name: 'Clinic A Long Continuity Name' }, { id: 's-2', name: 'Clinic B' }],
            tags: [{ id: 'tag-1', name: 'Tag Alpha' }],
            categories: [], locations: [], assignment_types: [], memberships: [],
          },
        };
        const propTable = cat.changeTable(
          propCtx,
          entry,
          [{ kind: 'changed', line: lineB, was: lineA }],
          [],
          cat.namer(propCtx),
          () => {},
          {},
        );
        const propWrapped = propTable.querySelectorAll('.dt-wrap').length;
        const propRpPills = propTable.querySelectorAll('.rc-prop-table .pill-list > .pill-item > .rp').length;
        const propTagPills = propTable.querySelectorAll('.rc-prop-table .pill-list > .pill-item > .tag-chip').length;

        console.log(JSON.stringify({ editable, readonly, propWrapped, propRpPills, propTagPills }));
        """,
    )
    for key, expected_check_role in (('editable', 'columnheader'), ('readonly', 'cell')):
        state = got[key]
        assert state['tableRole'] == 'table', state
        assert state['theadRole'] == 'rowgroup', state
        assert state['tbodyRole'] == 'rowgroup', state
        assert state['checkHeadRole'] == expected_check_role, state
        if expected_check_role == 'columnheader':
            assert state['checkHeadLabel'], state
        assert state['dataHeadRoles'] == ['columnheader'] * 4, state
        assert len(state['rowRoles']) >= 3 and set(state['rowRoles']) == {'row'}, state
        assert len(state['cellRoles']) >= 7 and set(state['cellRoles']) == {'cell'}, state
        assert state['wrappedCount'] == 0, state
        assert state['issuePillCount'] >= 2, state
    assert got['propWrapped'] == 0
    assert got['propRpPills'] >= 1 and got['propTagPills'] >= 1


def test_merged_pill_css_keeps_single_line_ellipsis_by_default_and_wraps_only_under_dt_wrap():
    css = _strip_comments(APP_CSS.read_text(encoding='utf-8'))
    screens = _extract_block(css, r'@layer\s+screens\s*\{')

    # Duplicate unconditional .rt-iline pill wrapping rule must be removed so pills stay single-line by default.
    assert not re.search(r'\.rt-iline\s+\.pill-list>\.pill-item>', screens), (
        'duplicate .rt-iline pill rule must not override single-line default pill styling'
    )
    # Single-line pill cap uses min(220px, 100%) on desktop and min(150px, 100%) on phone/narrow work pane.
    assert re.search(
        r'\.pill-list>\.pill-item>:is\(\.rp,\.tag-chip\)\s*\{\s*max-width\s*:\s*min\(220px,100%\)\s*\}',
        screens,
    ), 'shared pill-list cap must bound both .rp and .tag-chip to min(220px, 100%)'
    assert re.search(
        r'@media\(max-width:720px\)\s*\{\s*\.pill-list>\.pill-item>:is\(\.rp,\.tag-chip\)\s*\{\s*max-width\s*:\s*min\(150px,100%\)\s*\}\s*\}',
        screens,
    ), 'phone media query must cap pill-list pills at min(150px, 100%)'
    assert re.search(
        r'@container\s+work\s*\(max-width:720px\)\s*\{\s*\.pill-list>\.pill-item>:is\(\.rp,\.tag-chip\)\s*\{\s*max-width\s*:\s*min\(150px,100%\)\s*\}\s*\}',
        screens,
    ), 'narrow docked work container must cap pill-list pills at min(150px, 100%)'
    # Wrapping pills happens only under the user-toggled .dt-wrap class.
    assert re.search(
        r'\.dt-wrap\s+\.pill-list>\.pill-item>:is\(\.rp,\.tag-chip\)\s*\{[^}]*white-space\s*:\s*normal[^}]*border-radius\s*:\s*var\(--r-sm\)',
        screens,
    ), 'wrapped-column pill rule must live solely under .dt-wrap'
    assert re.search(
        r'\.dt-wrap\s+\.pill-list>\.pill-item>\.tag-chip\s+\.chip-text\s*\{[^}]*white-space\s*:\s*normal',
        screens,
    ), 'wrapped-column tag chips must unwrap .chip-text only under .dt-wrap'
    # Proposed-change line tables (.rc-prop-table) must not add unconditional pill-wrapping rules.
    assert not re.search(r'\.rc-prop-table[^{]*\.(?:rp|tag-chip|pill-list)[^{]*\{[^}]*white-space\s*:\s*normal', screens), (
        'proposed-change line tables must keep pills single-line with ellipsis by default'
    )


def test_mid_width_needs_attention_layout_rules_prevent_sideways_action_clipping():
    css = _strip_comments(APP_CSS.read_text(encoding='utf-8'))
    screens = _extract_block(css, r'@layer\s+screens\s*\{')

    # Rule cell wraps alongside What happens and Recommendation.
    assert re.search(
        r'\.rt-issues\s+td:is\(\[data-col=issue-rule\],\[data-col=issue-what\],\[data-col=issue-recommendation\]\)\s*\{\s*white-space\s*:\s*normal\s*\}',
        screens,
    ), 'issue-rule cell must wrap alongside issue-what and issue-recommendation'
    assert re.search(
        r'\.rt-issues\s+\.rt-rule-link\s*\{[^}]*white-space\s*:\s*normal',
        screens,
    ), 'rule link button in Needs attention must wrap instead of widening the column'
    # Who and where never shrink to nothing under each other, long numbers wrap instead of pushing past the cell, and the
    # least widths of the four columns together fit the narrowest pane that is not stacked, so no action is cut.
    assert re.search(
        r'\.rt-iline\s*\{[^}]*grid-template-columns\s*:\s*4ch\s+minmax\(104px,1fr\)\s+minmax\(104px,1fr\)\s+minmax\(min-content,max-content\)[^}]*min-width\s*:\s*0',
        screens,
    ), '.rt-iline must keep who and where readable, let its numbers wrap, and keep min-width: 0'
    assert re.search(r'\.rt-iline>\.rule-num\s*\{\s*white-space\s*:\s*normal\s*\}', screens)
    least = [int(re.search(r'\.rt-issues\s+(?:td)?\[data-col=issue-' + key + r'\][^{]*\{[^}]*min-width\s*:\s*(\d+)px', screens).group(1))
             for key in ('rule', 'lines', 'what', 'recommendation')]
    assert least[1] >= 440 and sum(least) + 36 < 1080, least
    assert not re.search(r'\.rt-ilines\s*\{[^}]*min-width\s*:\s*min-content', screens), (
        '.rt-ilines must not force min-width: min-content'
    )
    # Container-width stacked threshold covers mid-width panes (1024 laptop & docked-panel 1440) and resets sticky cells.
    stacked = _extract_block(screens, r'@container\s+collection\s*\(max-width:1080px\)\s*\{')
    assert '.rt-table.rt-issues' in stacked and 'display:grid' in stacked
    assert re.search(
        r'\.rt-table\.rt-issues\s+:is\(td,th\):is\(:first-child,\.dt-check\+:is\(td,th\)\)\s*\{[^}]*position\s*:\s*static[^}]*box-shadow\s*:\s*none',
        stacked,
    ), 'stacked mid-width issue table must clear desktop sticky offsets and hairline shadows'
    assert re.search(r'\.rt-issues\s+\.rt-iline\s*\{[^}]*grid-template-columns\s*:\s*4ch\s+minmax\(0,1fr\)', stacked)


def test_attention_browser_test_reads_computed_stacked_layout_instead_of_viewport_width():
    src = ATTENTION_BROWSER_TEST.read_text(encoding='utf-8')
    assert "viewport_size['width'] < 720" not in src, 'browser layout helper must not hardcode viewport width'
    assert "getComputedStyle(row).display==='grid'" in src, (
        'browser layout helper must detect stacked layout from computed row display'
    )
