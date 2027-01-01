"""A :has() rule never restyles the whole page.

When an element is added or removed, the browser restyles what the subjects of every rule with `:has()` before its subject
could match, for all such rules together. One subject that names nothing (`body:has(.x) .y>:not(.z)`), or that names
something every page is full of (`div`, `span`, `.pchip`), makes each added element restyle the page: 2,645 elements for
one toast on a month of 830 sessions. Name the subject's class, or put the `:has()` on the subject itself
(tests/test_browser_perf.py counts the elements)."""
import re

import pytest

from .test_web_css_tokens import PUBLIC

pytestmark = pytest.mark.invariant(guards=("apps/web/public/",))

# Every style file: some are linked by index.html, the others load with the page that needs them.
SHEETS = {path.name: path.read_text(encoding='utf-8') for path in sorted((PUBLIC / 'assets').glob('*.css'))}

# What a Schedule holds hundreds of: by tag, by an attribute (looked up by its name alone, whatever the value) or by class.
PLENTIFUL = {
    '', '*', 'div', 'span', 'b', 'small', 'strong', 'button', 'input', 'label', 'svg', 'time', 'td',
    '[role=tab]', '[role=row]', '[role=gridcell]', '[role=columnheader]', '[aria-hidden]', '[aria-hidden=true]',
    '.icon', '.icon-button', '.wb-icon', '.sr-only', '.label', '.dt-tool-label', '.rk-spot',
    '.pchip', '.pchip-name', '.wk-cell', '.wk-cell-mark',
}


def split(text, separators):
    """`text` split at `separators` outside brackets."""
    parts, depth, start = [], 0, 0
    for i, c in enumerate(text):
        depth += (c in '([') - (c in ')]')
        if not depth and c in separators:
            parts.append(text[start:i])
            start = i + 1
    return [p.strip() for p in [*parts, text[start:]] if p.strip()]


def compounds(selector):
    return split(selector, ' >~+')


def _strip_balanced_pseudos(compound):
    """Remove all pseudo-classes/pseudo-elements including nested functional ones like `:not(:has(...))`."""
    out = []
    i, n = 0, len(compound)
    while i < n:
        if compound[i] == ':':
            j = i + 1
            if j < n and compound[j] == ':':
                j += 1
            while j < n and (compound[j].isalnum() or compound[j] == '-'):
                j += 1
            if j < n and compound[j] == '(':
                depth = 1
                j += 1
                while j < n and depth > 0:
                    depth += (compound[j] == '(') - (compound[j] == ')')
                    j += 1
            i = j
        else:
            out.append(compound[i])
            i += 1
    return ''.join(out)


def named(compound):
    """What the browser can look `compound` up by: each :is()/:where() choice apart, other pseudo-classes left out."""
    match = re.search(r':(?:is|where)\(', compound)
    if match:
        start = match.end()
        depth, i = 1, start
        while i < len(compound) and depth > 0:
            depth += (compound[i] == '(') - (compound[i] == ')')
            i += 1
        inner = compound[start:i - 1]
        rest = compound[:match.start()] + compound[i:]
        return [n for c in split(inner, ',') for n in named(compounds(c)[-1] + rest)]
    return [_strip_balanced_pseudos(compound)]


def selectors(css):
    css = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
    return [s for head in re.findall(r'([^{};]+)\{', css) if not head.strip().startswith('@') for s in split(head, ',')]


def broad(selector):
    *before, subject = compounds(selector)
    return any(':has(' in c for c in before) and bool(PLENTIFUL & set(named(subject)))


def test_the_check_reads_selectors_as_the_browser_does():
    for selector in (
        'body:has(.dock-panel) .t td.a>:not(.b,.c)',
        '.page:not(:has(>div>.x))>div:has(>.y)',
        '.n:has(>.b)>span',
        '.c:has(.l) .pchip',
        '.p:has(>.t)>:is(.pchip-name,.pl-narrow)',
        'html:has(dialog:modal) :is(.a,div)',
        '.person-panel .page-tabs:has([role=tab]:nth-of-type(9)) [role=tab]',
        '.toolbar .field:has(>input[type=search])>label',
        '.sd-bar:has(>.team-box)>time',
        '.schedule-view[aria-busy="true"] :has(.side-panel,.view-legend)>:not(:has(.side-panel,.view-legend))',
        '.topbar .planner-bar:not(:has(.rota-switcher))>.icon-button',
        '.planner-body:has(>.rk-panel) .rk-spot',
        '.dt-toolbar:has(>.request-wishes>.request-wish-summary:not([hidden])) .dt-tool:not(.dt-saved) .dt-tool-label',
        '.section-head .actions:has(>.button~.button~.button) .button:has(>.icon)>.label',
        '.sheet-grid tbody tr:has(+.sheet-group-start)>td',
        ':is(.fx-verdict-words,.fx-answer):has(>[data-help])>strong',
        '.wb-schedule .wk-grid:not(.mo) .wk-cell:has(.iss-mark,.pchip.gap)>.wk-coverage-state>[aria-hidden]',
        '.t:is(:hover,:has(.x))>.y>svg:first-child',
        '.wk-cell:has(>.wk-check-hit)>.wk-cell-mark',
        '.pg-chip:has(>.clash-tag)>.wb-icon',
    ):
        assert broad(selector), selector
    for selector in (
        '.t>span:has(~.b)',
        'body:has(.dock-panel) .t :is(.button,.why)',
        '.n:is(.a,.b)>span',
        '.a:has(>.b) td.c',
        'html:has(.x) #main',
        '.a:has(+.b) [data-col=when]',
        '.page>div:has(>.y):not(:has(>.x))',
        '.toolbar .field>label:has(~input[type=search])',
        '.person-panel .page-tabs.is-crowded [role=tab]',
        '.wk-cell>.wk-cell-mark:has(~.wk-check-hit)',
        '.pg-chip>.wb-icon:has(~.clash-tag)',
    ):
        assert not broad(selector), selector


def test_no_has_rule_has_a_subject_the_page_is_full_of():
    offenders = [f'{sheet}: {s}' for sheet, css in SHEETS.items() for s in selectors(css) if broad(s)]
    assert not offenders, "name the subject's class, or put :has() on the subject itself:\n" + '\n'.join(offenders)
