"""Shared controls have one home . Each row names a pattern only its owning
module may build: a copy anywhere else fails here, fast and without a browser, naming the helper to use instead.

RATCHET lists the remaining copies. It may only shrink: when a
copy is removed, its count must come down too, so a fixed site cannot quietly come back.
"""
import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / 'apps/web/src'

# The program inside a saved interactive page. It runs alone in that file and cannot load dom.ts, so it holds its own
# search box, tip and popup words; its look follows the same tokens (DESIGN.md, The interactive page).
SAVED_PAGE = 'schedule_page.ts'
# (name, pattern, owning files, what to use instead)
OWNED = [
    ('placement', r"\b(?:tether|untether|viewportBottom)\(", {'dom.ts'},
     'placeNear() in dom.ts: the one placement engine (flip, footer ceiling, viewport clamp, arrow)'),
    ('anchored top', r"setProperty\('top'", {'dom.ts', 'feedback_capture.ts', SAVED_PAGE},
     'placeNear() in dom.ts places a panel against its anchor; do not position one by hand'),
    # The collection helpers keep their labelled menus inside a dialog (optionMenu, Saved views, the column menu).
    ('menu', r"class:['`]menu-list|role:'menu'|\bcond-menu(?![-\w])|\browMenu\(", {'dom.ts', 'table_view.ts', 'table_menu.ts'},
     'menu() in dom.ts (items as data; the popup is the menu, a child menu inside an open popover)'),
    ('popup aria', r"'aria-haspopup'", {'dom.ts', 'picker.ts', 'date_picker.ts', SAVED_PAGE},
     'opens(trigger, "menu" | "dialog") in dom.ts, or menu(), which says what the button opens'),
    # A group's header is its own toggle (no disclosure arrow): built only by groupToggle (a surface passes its class).
    ('group toggle', r"class:'[^']*\b(?:wk-toggle|dt-group-toggle|tl-gtoggle|rule-group-toggle|rt-toggle)(?![-\w])", {'dom.ts'},
     'groupToggle() in dom.ts: the header is the button, its count chip says "N hidden" when collapsed'),
    # Nor any disclosure arrow, whatever the class (L-TIMELINE-1: a head flipping chevronRight/chevronDown on its state).
    ('disclosure arrow', r"'chevron(?:Right|Down)'\s*:\s*'chevron(?:Right|Down)'", set(),
     'groupToggle() in dom.ts: open or closed is said in words on the count chip, never with an arrow'),
    # One segmented choice: a radio group built by segmented() (words on the buttons, one Tab stop).
    # (Radio cards and swatches, e.g. name formats, colours, rule cards, are a different control and not counted.)
    ('segmented', r"class:['`]segmented(?![-\w])", {'dom.ts'},
     'segmented() in dom.ts: a radiogroup of worded options, arrows move, Space/auto chooses'),
    # One step rail (the number stepper of a field, stepper-box, is another control).
    ('step rail', r"class:['`](?:stepper|step-rail)(?![-\w])|class:['`]step-link", {'dom.ts'},
     'stepper() in dom.ts: numbered steps, done with a check, the current one aria-current="step"'),
    # One tab set: tabs() (APG Tabs; manual or auto activation, lazy panels).
    ('tabs', r"role:'tablist'", {'dom.ts'}, 'tabs() in dom.ts (activation, cls, panelsCls)'),
    # One "+N": overflowMore() for the button, moreWords() ("and N more") in a sentence; never "+N more" by hand.
    ('overflow', r"\+ ?\$\{[^}`]*\} more|class:['`][^'`]*\bpill-more\b", {'dom.ts'},
     'overflowMore() (a "+N" button) or moreWords() (a sentence) in dom.ts'),
    # One search box in a panel: panelSearch() (named; Esc clears first, then the panel or dock). The collection toolbar
    # builds its box with it too (live 235391b: a docked list's first Esc closed it with the text in it). The picker's and
    # the command palette's (a combobox) are their own.
    ('panel search', r"type:'search'", {'dom.ts', 'picker.ts', 'palette.ts', SAVED_PAGE},
     'panelSearch() in dom.ts (named, Esc clears what is typed first)'),
    # One way to ask who can work a session (PERF async fill-options): a job where workers serve jobs, its pages,
    # cancel on change, the exact fingerprint. Never a direct POST elsewhere (a 4-minute synchronous wait).
    ('fill options', r"/api/planner/fill-options", {'candidates.ts'},
     'candidates.ts fillOptions() (or askCandidates for its pages)'),
]
# {(name, file): copies still allowed}. May only shrink.
RATCHET = {
    # Still hand-built: planner_week.ts's hidden placeholder input for candidateList.
    ('panel search', 'planner_week.ts'): 1,
    # Tab sets still hand-built: app.ts page tabs (wave-1 audit-words changes those lines); forms.ts session editor
    # (its panels live inside the form grid around the form's footer; tabs() would need a panel host first).
    ('tabs', 'app.ts'): 1, ('tabs', 'forms.ts'): 1,
    # Score check's rail: wave-1 audit-words changes those lines.
    ('step rail', 'score_check.ts'): 1,
    # Segmented choices still hand-built: app.ts Appearance (names-c19b; becomes the Account menu's radio items) and
    # Auto-schedule priorities (autosched-stop, autosched-no-chain); drafts.ts (audit-words, fixlist-live-fixes,
    # footer-health-click); fairness.ts (names-c19b). Lanes: fix_list.ts FIXLIST; segment.ts.
    ('segmented', 'app.ts'): 2, ('segmented', 'drafts.ts'): 1, ('segmented', 'fairness.ts'): 1, ('segmented', 'fix_list.ts'): 1,
    ('segmented', 'segment.ts'): 1,
    # Group headers still drawn with a chevron: planner_people.ts and rules_tree.ts

    # (the per-rule toggle, kept with its column head "Show all lines" so the tree changes at once) wait for wave-1
    # audit-words, footer-health-click, legend-gaps and names-c19b, which change those lines.
    ('group toggle', 'planner_people.ts'): 1, ('group toggle', 'rules_tree.ts'): 2,
    ('disclosure arrow', 'planner_people.ts'): 1, ('disclosure arrow', 'rules_tree.ts'): 2,
    # Menus still built by hand. app.ts: Account (composite popover with avatar header + segmented Appearance radio group).
    # planner_week.ts (inline panel shortcuts) and score.ts (ul.menu-list). Rota/Schedule tools and schedule_export.ts
    # Presets now use dom.ts menu().
    ('menu', 'app.ts'): 2, ('menu', 'planner_week.ts'): 2, ('menu', 'score.ts'): 2,
    # Popup ARIA still written by hand (use popup()/opens()):
    ('popup aria', 'app.ts'): 6, ('popup aria', 'bulk_change.ts'): 1, ('popup aria', 'fairness.ts'): 1,
    ('popup aria', 'fix_list.ts'): 1, ('popup aria', 'issue_marker.ts'): 1, ('popup aria', 'planner_week.ts'): 1,
    ('popup aria', 'rule_line_reach.ts'): 1,
    ('popup aria', 'score.ts'): 1, ('popup aria', 'score_check.ts'): 7, ('popup aria', 'table_view.ts'): 2,
}


def code(text):
    """The source without comments, so a comment naming a helper is not a call."""
    text = re.sub(r'/\*.*?\*/', '', text, flags=re.S)
    return re.sub(r'(?m)(^|[^:\'"`\\])//.*$', r'\1', text)


def counts(pattern):
    found = {}
    for path in sorted(SRC.glob('*.ts')):
        if path.name == 'generated.ts':
            continue
        n = len(re.findall(pattern, code(path.read_text(encoding='utf-8'))))
        if n:
            found[path.name] = n
    return found


@pytest.mark.parametrize('name,pattern,owners,instead', OWNED, ids=[row[0] for row in OWNED])
def test_shared_control_is_built_only_by_its_owner(name, pattern, owners, instead):
    found = {f: n for f, n in counts(pattern).items() if f not in owners}
    over = {f: n for f, n in found.items() if n > RATCHET.get((name, f), 0)}
    assert not over, f'{name} built outside {", ".join(sorted(owners))}: {over}. Use {instead}.'
    fixed = {f: n for (row, f), n in RATCHET.items() if row == name and found.get(f, 0) < n}
    assert not fixed, f'{name}: fewer copies now, lower RATCHET to {found}'


def test_the_owners_still_hold_the_helpers():
    dom = (SRC / 'dom.ts').read_text(encoding='utf-8')
    assert re.search(r'export function placeNear\(', dom)
    # popover, the hover card and the picker are all placed by it (no engine of their own).
    assert len(re.findall(r'\bplaceNear\(', code(dom))) >= 3
    assert 'placeNear(' in (SRC / 'picker.ts').read_text(encoding='utf-8')
    # The collection toolbar's search is the panel search (Esc clears first), not a box of its own.
    assert 'panelSearch(' in code((SRC / 'table_view.ts').read_text(encoding='utf-8'))
    # One action menu and one way for a button to say what it opens.
    assert re.search(r'export function menu\(', dom) and re.search(r'export function opens<', dom)
    assert re.search(r'export function segmented<', dom), 'segmented(): the one segmented choice'
    assert re.search(r'export function stepper\(', dom), 'stepper(): the one step rail'
    assert 'export function overflowMore(' in dom and 'export const moreWords=' in dom
    assert 'export function panelSearch(' in dom
    assert re.search(r'export const popup=', dom), "popup(kind): the one source of a button's popup ARIA"


def test_comments_do_not_count():
    assert code("a(); // tether(x)\n/* viewportBottom() */ b('http://x');") == "a(); \n b('http://x');"


def test_bottom_bars_take_their_layer_from_the_one_scale():
    """Floating layers come from one scale (app.css :root, DESIGN.md › Visual contract): the selection bar and the rule
    highlight bar share --z-bottom-bar, and the highlight rises above the selection bar while it shows (live 235391b: the
    bar covered the locked highlight)."""
    css = (SRC.parents[0] / 'public/assets/app.css').read_text(encoding='utf-8')
    assert re.search(r'--z-bottom-bar:\d+', css)
    for selector in (r'\.selection-bar\{', r'\.rk-spot\{position:fixed'):
        rule = re.search(selector + r'[^}]*\}', css).group(0)
        assert 'z-index:var(--z-bottom-bar)' in rule, rule
    assert re.search(r'html\.has-selection-bar \.rk-spot\{bottom:calc\([^}]*--selection-bar-h', css)
    selection_bar = (SRC / 'selection_bar.ts').read_text(encoding='utf-8')
    assert "toggleClass(document.documentElement,'has-selection-bar'," in selection_bar


def test_footer_links_and_legend_overflow_draw_their_focus_ring_inside_the_clipped_strip():
    """D-163 keeps View settings as the single owner of legend content; the legend's remaining +N control still needs the
    shared inside-ring rule because the strip clips its contents."""
    css = (SRC.parents[0] / 'public/assets/app.css').read_text(encoding='utf-8')
    rule = re.search(r':is\(([^{]*)\):focus-visible\{outline-offset:-2px\}', css)
    assert rule, 'the one inside-ring focus rule is missing'
    selectors = {s.strip() for s in rule.group(1).split(',')}
    # The Week's sticky row head sits at the scroller's left edge, which would cut an outside ring (issue 1795).
    assert {'.app-footer .link-button', '.view-legend .pill-more', '.wk-rowhead'} <= selectors, sorted(selectors)
