"""Compiled-client and CSS guards for Rules › Needs attention: named sections and lists, mid-width layout, single-line pill caps."""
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
    generated_module_url = (client_modules / 'generated.js').as_uri()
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


def test_needs_attention_is_named_sections_of_lists_and_proposed_table_uses_shared_pill_lists(client_modules):
    """A screen reader gets the region, each section under its heading, one list item per question and per issue, and a
    control that says what it opens; reading alone offers no action. The proposed-change table emits unwrapped pill lists."""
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
          const region = host.querySelector('.tf'), section = region.querySelector('.tf-section'), more = region.querySelector('.tf-more');
          const texts = n => n.querySelectorAll('button').map(b => b.textContent.trim());
          return {
            tables: region.querySelectorAll('table').length, checks: region.querySelectorAll('input').length,
            role: region.getAttribute('role'), label: region.getAttribute('aria-label'), focusable: region.getAttribute('tabindex'),
            section: section.getAttribute('data-section'), heading: region.querySelector('#' + section.getAttribute('aria-labelledby')).textContent,
            lists: [section.querySelector('.tf-groups').tagName, section.querySelector('.tf-group').tagName, section.querySelector('.tf-items').tagName, section.querySelector('.rt-issue').tagName].map(t => t.toLowerCase()),
            opens: [more.getAttribute('aria-expanded'), !!region.querySelector('#' + more.getAttribute('aria-controls'))],
            names: region.querySelector('.tf-names').querySelectorAll('li').map(n => n.textContent),
            sentences: region.querySelectorAll('.rt-iline .rt-iline-say .rs-text').length,
            actions: [...texts(region.querySelector('.tf-acts')), ...texts(region.querySelector('.rt-rec'))],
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
    for key, actions in (('editable', ['Let it end · acknowledge…']), ('readonly', [])):
        state = got[key]
        assert (state['tables'], state['checks']) == (0, 0), state
        assert (state['role'], state['label'], state['focusable']) == ('region', 'Issues', '0'), state
        assert (state['section'], state['heading']) == ('look', 'Worth a look 1'), state
        assert state['lists'] == ['ul', 'li', 'ul', 'li'] and state['opens'] == ['true', True], state
        assert len(state['names']) == 1 and state['sentences'] == 1, state  # one sentence per line
        assert state['actions'] == actions, state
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
    # The picture and the sentences may shrink; the actions keep a width of their own.
    for row in (r'\.tf-row', r'\.rt-issue'):
        assert re.search(row + r'\{[^}]*grid-template-columns:[^;}]*minmax\(0,1fr\) 200px', screens), row
    assert re.search(r'\.tf-acts>\.button\{[^}]*white-space:normal', screens), 'a long action wraps instead of widening its row'
    # Issue lines allow a minmax(0, 1fr) sentence without forcing min-width: min-content.
    assert re.search(
        r'\.rt-iline\s*\{[^}]*grid-template-columns\s*:\s*4ch\s+minmax\(0,1fr\);[^}]*min-width\s*:\s*0',
        screens,
    ), '.rt-iline must let its sentence shrink: minmax(0, 1fr) and min-width: 0'
    assert not re.search(r'\.rt-ilines\s*\{[^}]*min-width\s*:\s*min-content', screens), (
        '.rt-ilines must not force min-width: min-content'
    )
    # A narrow pane, not a narrow window, puts the parts of a row under each other (1024 laptop, 1440 with a docked panel).
    assert re.search(r'@container work \(max-width:900px\)\{\s*\.tf-row,\.rt-issue\{grid-template-columns:minmax\(0,1fr\)', screens)


def test_attention_browser_test_reads_the_drawn_layout_instead_of_viewport_width():
    src = ATTENTION_BROWSER_TEST.read_text(encoding='utf-8')
    assert "viewport_size['width'] < 720" not in src, 'browser layout helper must not hardcode viewport width'
