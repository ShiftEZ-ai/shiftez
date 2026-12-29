"""Design rules checked in the web source (no browser)."""
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.invariant

SRC = Path(__file__).resolve().parents[1] / 'apps/web/src'


def test_no_native_date_inputs():
    """FE-01 / SR-23: no browser date picker anywhere (DESIGN.md "Dates"): a raw date input is always handed to the
    shared date field (date_picker.ts dateInput), which turns it into a text field with the shared calendar, and never
    redefines input.value with Object.defineProperty."""
    loose = []
    for path in SRC.glob('*.ts'):
        text = path.read_text(encoding='utf-8')
        for m in re.finditer(r"(\w+)=el\('input',\{type:'(date|datetime-local|time)'", text):
            if not re.search(rf"dateInput\({m.group(1)}\b", text):
                loose.append(f'{path.name}: {m.group(1)} ({m.group(2)})')
    assert not loose, loose
    date_picker = (SRC / 'date_picker.ts').read_text(encoding='utf-8')
    assert 'Object.defineProperty' not in date_picker, 'date_picker.ts must not override input.value per element'


def test_rota_status_takes_its_tone_from_the_one_palette():
    """L11 (DESIGN.md status palette): a rota's one status goes through statusBadge, so its class is a Tone, never a state
    name; and the review strip's facts are a factLine (CSS separators), never a literal " · " that can end a line."""
    app = (SRC / 'app.ts').read_text(encoding='utf-8')
    pill = re.search(r'function rotaStatusPill\(.*?\n}', app, re.S).group(0)
    assert 'statusBadge(' in pill and "'rota-status '+" not in pill
    css = (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')
    assert not re.search(r'\.rota-status\.(submitted|approved|published|outdated)\b', css)
    governance = (SRC / 'governance.ts').read_text(encoding='utf-8')
    strip = re.search(r'export function reviewPanel\(.*?\n}', governance, re.S).group(0)
    assert 'factLine(' in strip and 'review-step' not in strip


def test_month_cell_pills_keep_a_24px_pitch():
    """WCAG 2.2 SC 2.5.8 spacing exception: Month draws its pills at --pill-h-compact (under 24 px), so they stack at the
    cell's one pill gap and every pitch is at least 24 px; no screen rule gives a day cell a narrower gap of its own.
    Paper (the export) has no pointer targets, so the Month export keeps its denser gap and its fit-page scale."""
    css = (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')
    tokens = {k: int(v) for k, v in re.findall(r'--(pill-h-compact|pill-gap):(\d+)px', css)}
    assert tokens['pill-h-compact'] + tokens['pill-gap'] >= 24, tokens
    gaps = []
    for selector, body in re.findall(r'([^{}]*)\{([^{}]*)\}', css):
        parts = [p.strip() for p in selector.split('*/')[-1].split(',')]
        gap = re.search(r'(?:^|;)gap:([^;]+)', body)
        if gap and any(re.search(r'\.wk-cell(?:[.:][\w-]+)*$', p) and not p.startswith('.export-body ') for p in parts):
            gaps.append((selector.split('*/')[-1].strip(), gap.group(1).strip()))
    assert gaps == [('.wk-cell', 'var(--pill-gap)')], gaps


def test_the_phone_touch_block_covers_checkboxes_radios_and_the_legend_more():
    """DESIGN.md touch targets (WCAG 2.2 SC 2.5.5): the one phone block gives a checkbox's or radio's label row 44 px, a
    row selection box a 44 px native label, a switch a 44 px ::before, the Rules list three 44 px columns, a person's
    name in a list 44 px, and the legend one 44 px line (tests/test_browser_a11y.py measures them)."""
    css = (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')
    block = css[css.index('@media(max-width:720px){\n  :root{--target:44px}'):]
    block = block[:block.index('\n}\n')]
    for rule in (':root label:has(>input:is([type=checkbox],[type=radio])):not(.wk-check-hit){min-width:var(--target);min-height:var(--target)}',
                 ':root .dt-check-hit{display:inline-grid;width:var(--target);height:var(--target);place-items:center;vertical-align:middle;cursor:pointer}',
                 ':root .view-legend{min-height:calc(var(--target) + 1px);padding-block:0}',
                 ':root input.switch::before{inset:min(0px,calc(50% - var(--target)/2))}',
                 ':root .rt-row{grid-template-columns:repeat(3,var(--target)) minmax(0,1fr);column-gap:0}',
                 ':root :is(.dt-card,.dt-table td) .link-button.person-link:not(.pchip){min-height:var(--target)}',
                 ':root .wk-cell button.iss-mark::after{inset-inline:min(0px,calc(100% - var(--target))) 0}',
                 ':root .wk-cell:has(>.wk-cell-mark){--wk-clear:calc(var(--pill-h) + var(--target) - 5px)}',
                 ':root .wk-cell:has(>.wk-cell-mark):not(:has(>.wk-check-hit)){--wk-clear:calc(var(--target) - 5px)}'):
        assert rule in block, rule


def test_a_team_box_is_never_a_size_container():
    """A size query container has no content width (CSS Containment 3, size containment), so a team sized by its names
    (the List's People cell, the Day bar) would shrink to empty pills (tests/test_browser_team_box.py measures them)."""
    css = re.sub(r'/\*.*?\*/', '', ''.join(p.read_text(encoding='utf-8') for p in (SRC.parent / 'public/assets').glob('*.css')), flags=re.S)
    found = [selector.strip() for selector, body in re.findall(r'([^{}]+)\{([^{}]*)\}', css)
             if '.team-box' in selector and re.search(r'\bcontainer(-type)?:(?!normal)', body)]
    assert not found, found


def test_cards_config_help_events_and_calendar_layout_guards():
    """Static guards for S-15, S-25, S-26, S-31 and W-14."""
    css = (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')
    app = (SRC / 'app.ts').read_text(encoding='utf-8')
    dom = (SRC / 'dom.ts').read_text(encoding='utf-8')
    home = (SRC / 'home.ts').read_text(encoding='utf-8')
    notifications = (SRC / 'notifications.ts').read_text(encoding='utf-8')

    # S-15: Home waiting count is a flex item aligned on the same line as the All link.
    assert re.search(r'\.home-links\{[^}]*align-items:center', css)
    assert "class:'home-waiting'" in home

    # S-25: .config-nav reveals the active section on both axes after mount; desktop layout keeps stable gutter and head height.
    assert 'function revealConfigNav(' in app
    assert 'revealConfigNav(main,!changedPage)' in app
    assert 'html:has(.config-layout){scrollbar-gutter:stable}' in css
    assert '.config-pane>.section-head{min-height:36px}' in css

    # S-26: help buttons pair with field labels/legends through attachHelp rather than naked sibling .after() in column .field.
    assert 'export function attachHelp(' in dom
    assert '.field-head{display:flex;align-items:center;' in css
    assert '.help-tail{display:inline-flex;align-items:center;gap:var(--space-1);white-space:nowrap}' in css
    assert '--space-1:4px' in css
    assert not re.search(r"label\?\.after\([^)]*field-help", app)
    for ts_file in sorted(SRC.glob('*.ts')):
        src = ts_file.read_text(encoding='utf-8')
        assert not re.search(r"querySelector\('label'\)\?\.after\([^)]*helpButton", src), ts_file.name
        assert not re.search(r"querySelector\('legend'\)\?\.append\([^)]*helpButton", src), ts_file.name

    # S-31: Events table uses an inline-size container query so Alert selects reflow without sideways scroll or clipping.
    assert '.dn-panel{container:dn-panel/inline-size}' in css
    assert '@container dn-panel (max-width:620px)' in css
    assert 'td.dataset.label=c[1]' in notifications

    # W-14: Calendar subscription's unsubscribed state explains what Subscribe creates and shares.
    sub = app[app.index('function subscriptionPanel('):app.index('function subscriptionDialog(')]
    assert "const status=!state.active?''" not in sub
    assert 'Creates a private read-only calendar link with your published duties and events.' in sub


def test_search_wraps_size_from_placeholder_length_and_checkbox_column_aligns():
    """S-16 / S-19 / S-21: collection search boxes use --ph for min-width so placeholders never clip mid-word, the
    empty-view toolbar rule covers every Schedule view, and table selection checkboxes share one left edge."""
    css = (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')
    assert re.search(r'\.dt-search-wrap\{[^}]*var\(--ph', css)
    assert '.planner-bar.has-empty-primary .add-session{display:none}' in css
    assert 'body:has(#schedule-view .empty-state .button.primary)' not in css
    assert 'has-empty-primary' in (SRC / 'app.ts').read_text(encoding='utf-8')
    assert re.search(r'\.dt-check\{[^}]*padding-left:var\(--space-2\);[^}]*text-align:left', css)
    assert '--space-2:8px' in css
    assert '.dt-table:has(.dt-check-head) td.dt-check{text-align:center}' not in css


def test_rule_info_buttons_use_shared_help_button():
    """Rule About and family info buttons reuse helpButton (data-help + icon-button) so touch taps open them and phone
    targets reach 44 px through the shared touch-target block."""
    src = (SRC / 'rule_catalogue.ts').read_text(encoding='utf-8')
    assert not re.search(r"el\('button',[^)]*'rc-info'", src)
    assert len(re.findall(r"helpButton\([^)]*'rc-info'", src)) == 2


def test_rules_header_duty_staffing_approvals_uses_compact_icon():
    """Both Rules headers wrap Duty staffing approvals in compact() with an icon so it carries an SVG and shrinks at 1024 px."""
    for name in ('app.ts', 'rules_tree.ts'):
        src = (SRC / name).read_text(encoding='utf-8')
        assert re.search(r"compact\(button\('Duty staffing approvals',[^\n]+\),'clock'\)", src), name


def test_narrow_planner_grid_keeps_one_vertical_scroll_box_and_no_nested_has():
    """At <=1100px, Schedule views with their own inner scroller (.wk-scroller, .table-scroll, .tl, .ppl) stay in a
    viewport-height flex pane so the document never scrolls their sticky day header under the sticky toolbar; views
    without an inner scroller (phone Agenda, Day, Year) keep window scrolling. Also guard against nested :has()."""
    css = (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')
    no_comments = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
    # CSS Selectors 4 forbids nested :has() inside :has() — browsers drop the entire selector list.
    for match in re.finditer(r':has\(', no_comments):
        depth = 1
        pos = match.end()
        while pos < len(no_comments) and depth > 0:
            if no_comments.startswith(':has(', pos):
                raise AssertionError(f'Nested :has() selector at offset {pos}: {no_comments[match.start():pos + 40]!r}')
            depth += {'(': 1, ')': -1}.get(no_comments[pos], 0)
            pos += 1
    assert 'max-height:75vh' not in no_comments
    media_blocks = []
    for match in re.finditer(r'@media\s*\(\s*max-width\s*:\s*1100px\s*\)\s*\{', no_comments):
        depth, pos = 1, match.end()
        while pos < len(no_comments) and depth > 0:
            depth += {'{': 1, '}': -1}.get(no_comments[pos], 0)
            pos += 1
        media_blocks.append(no_comments[match.end():pos - 1])
    narrow = '\n'.join(media_blocks)
    assert re.search(
        r'\.workspace-shell:has\([^{}]*\.wk-scroller[^{}]*\)\{height:100dvh;min-height:0\}',
        narrow,
    ), 'narrow Schedule grid views must contain .workspace-shell to 100dvh'
    assert re.search(
        r'\.page\.page-planner:has\([^{}]*\.wk-scroller[^{}]*\)\{[^{}]*overflow:hidden[^{}]*display:flex[^{}]*flex-direction:column',
        narrow,
    ), 'narrow Schedule grid views must keep .page.page-planner in flex containment'
    assert re.search(
        r'\.page\.page-planner:not\(:has\([^{}]*\.wk-scroller[^{}]*\)\)\{height:auto;overflow:visible;display:block\}',
        narrow,
    ), 'narrow non-grid Schedule views (phone Agenda) must preserve window scrolling'
    assert re.search(
        r'\.page-planner:not\(:has\([^{}]*\.wk-scroller[^{}]*\)\) \.view-legend',
        narrow,
    ), 'narrow sticky-legend bottom offset must apply only to window-scrolling Schedule views'


def test_phone_planner_topbar_keeps_rota_title_readable_on_row_one():
    """Issue 1388 / S-39: on phone-narrow headers (<= 720px), the rota title gets the full row-1 slot between Menu and
    Bell/Account while status pills, direct planner buttons (e.g. Capture baseline), and workflow actions sit on row 2+
    and wrap within the viewport width without squeezing the title or overflowing horizontally."""
    css = (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')
    marker = '@container work (max-width:720px){\n  .topbar.has-planner{'
    assert marker in css, 'missing narrow-column planner topbar block'
    start = css.index(marker)
    depth = 0
    end = start
    for i in range(css.index('{', start), len(css)):
        depth += {'{': 1, '}': -1}.get(css[i], 0)
        if depth == 0:
            end = i + 1
            break
    block = css[start:end]

    # Row 1: menu (0), rota-switcher (1) with full remaining width and no negative left margin, bell/account (3).
    assert re.search(
        r'\.topbar \.planner-bar>\.rota-switcher\{[^}]*order:1;[^}]*flex:1 1 0;[^}]*min-width:0;[^}]*margin-left:0',
        block,
    ), block
    assert re.search(
        r'\.topbar \.planner-bar>\.rota-switcher \.rota-name\{[^}]*white-space:normal;[^}]*-webkit-line-clamp:2;[^}]*overflow-wrap:break-word',
        block,
    ), block
    # Line break at order 4 stays active whenever a rota switcher or status pill is present.
    assert ".topbar.has-planner::after{content:'';order:4;flex-basis:100%;height:0}" in block
    assert '.topbar.has-planner:not(:has(.rota-switcher,.rota-status))::after{display:none}' in block
    # Row 2+: status pills (5), direct planner buttons including Capture baseline (6), and wrapping workflow actions (7).
    assert re.search(r'\.topbar \.planner-bar>:is\(\.rota-status,\.baseline-drift,\.g-scope\)\{order:5;', block), block
    assert '.topbar .planner-bar>:is(.icon-button,.auto-button,.button:not(.g-scope)){order:6}' in block
    assert re.search(
        r'\.topbar \.planner-bar>\.actions\{[^}]*order:7;[^}]*max-width:100%;[^}]*flex-wrap:wrap',
        block,
    ), block
    assert re.search(
        r'\.topbar \.planner-bar>\.actions>\.health-pill\{[^}]*max-width:100%;[^}]*white-space:normal',
        block,
    ), block


def test_rules_conflict_action_wraps_and_page_tabs_share_scroll_fade_cues():
    """Issue 1395: Rules conflict rows keep Open both full-width and wrapped inside narrow containers instead of
    shrinking or clipping off the list edge, and every .page-tabs strip shares the fade-start/fade-end scroll cue."""
    css = (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')
    dom = (SRC / 'dom.ts').read_text(encoding='utf-8')
    person_profile = (SRC / 'person_profile.ts').read_text(encoding='utf-8')

    # Rules conflict row: wraps cleanly, text shrinks inside min-width:0, Open both never shrinks below its label.
    assert re.search(r'\.rt-conflict-in\{[^}]*flex-wrap:wrap[^}]*min-width:0', css)
    assert re.search(r'\.rt-conflict-in>:not\(\.iss-mark,\.button\)\{[^}]*min-width:0', css)
    assert '.rt-conflict-in>.button{flex:none}' in css

    marker = '@container work (max-width:720px){\n  .rt-row{padding-inline:var(--space-2)}'
    assert marker in css, 'missing narrow-column Rules list block'
    assert '--space-2:8px' in css and '--space-5:20px' in css
    start = css.index(marker)
    depth = 0
    end = start
    for i in range(css.index('{', start), len(css)):
        depth += {'{': 1, '}': -1}.get(css[i], 0)
        if depth == 0:
            end = i + 1
            break
    rt_narrow = css[start:end]
    assert '.rt-conflict-in{align-items:flex-start}' in rt_narrow, rt_narrow
    assert '.rt-conflict-in>:not(.iss-mark,.button){flex-basis:calc(100% - 28px)}' in rt_narrow, rt_narrow
    assert '.rt-conflict-in>.button{margin-left:var(--space-5)}' in rt_narrow, rt_narrow

    # Shared .page-tabs scroll-fade cues cover every multi-tab page (Access, System, Person panel, etc.), not only
    # .person-panel, with one handler in dom.ts.
    assert '\n.page-tabs.fade-end{' in css
    assert '\n.page-tabs.fade-start{' in css
    assert '\n.page-tabs.fade-start.fade-end{' in css
    # The panel's row is the only one that stays while text scrolls behind it: the same classes, but its tabs fade into its
    # own ground, because a mask would let that text show through (issue 4269).
    assert '.person-panel .page-tabs{position:sticky' in css
    assert '.person-panel .page-tabs:is(.fade-start,.fade-end){--fade:56px;-webkit-mask-image:none;mask-image:none}' in css
    assert 'export function syncTabStripFade(' in dom
    assert "classList.toggle('fade-start'" not in person_profile
    assert "classList.toggle('fade-end'" not in person_profile


def test_configuration_nav_reserves_footer_height_and_re_reveals_on_resize():
    """Configuration nav reserves the desktop status-footer and topbar height from first paint, adds scroll padding and
    bottom clearance for the active marker, drops trailing last-group margin, and observes nav size changes so active
    sections stay fully inside the visible scrollport without a stale horizontal-only frame callback."""
    css = (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')
    app = (SRC / 'app.ts').read_text(encoding='utf-8')

    nav_rule = re.search(r'\n\.config-nav\{([^}]+)\}', css)
    assert nav_rule, 'missing desktop .config-nav rule'
    body = nav_rule.group(1)
    assert 'var(--topbar-height,var(--top-h))' in body, body
    assert 'var(--status-footer-height,36px)' in body, body
    assert 'var(--status-footer-height,0px)' not in body, body
    assert 'scroll-padding:8px' in body, body
    assert 'padding:var(--space-0-5) var(--space-0-5) var(--space-1-5)' in body, body
    assert '--space-0-5:2px' in css and '--space-1-5:6px' in css
    assert '.config-group:last-child{margin-bottom:0}' in css

    catalogue = app[app.index('async function renderCatalogue('):app.index('async function drawSection()')]
    assert 'observeSize(nav,()=>revealConfigNav(nav))' in catalogue
    assert 'nav.scrollLeft=a.offsetLeft' not in catalogue
    assert "if(!changedPage&&main.querySelector('.config-nav'))captureConfigNavScroll(main);" in app


def test_phone_people_timeline_keeps_names_readable_and_wrapping():
    """On phone viewports (<= 720px), the timeline name column gives shared-prefix names room to wrap across two lines
    instead of clipping every row to a narrow single-line prefix, while keeping full-name hover fallback and phone row
    height in sync with the shared phone breakpoint."""
    css = (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')
    timeline = (SRC / 'timeline.ts').read_text(encoding='utf-8')

    marker = '@media (max-width:720px){.tl{'
    assert marker in css, 'missing phone timeline media block'
    start = css.index(marker)
    depth = 0
    end = start
    for i in range(css.index('{', start), len(css)):
        depth += {'{': 1, '}': -1}.get(css[i], 0)
        if depth == 0:
            end = i + 1
            break
    block = css[start:end]

    name_width = re.search(r'\.tl\{[^}]*--tl-name:(\d+)px', block)
    assert name_width and int(name_width.group(1)) >= 160, block
    assert not re.search(r'\.tl-one\{[^}]*--tl-name:\d+px', block), block
    assert re.search(r'\.tl-who\{[^}]*padding:var\(--space-1\) var\(--space-2-5\)', block), block
    assert re.search(
        r'\.tl-nm b\{[^}]*white-space:normal;[^}]*display:-webkit-box;[^}]*-webkit-line-clamp:2;[^}]*overflow-wrap:anywhere;[^}]*font-size:var\(--text-sm\);[^}]*line-height:1\.25',
        block,
    ), block
    assert '--space-1:4px' in css and '--space-2-5:10px' in css and '--text-sm:13px' in css

    assert 'phoneQuery' in timeline
    assert 'layoutRow(r,span,width,compact,spec.oneLine,spec.fold,twoLine)' in timeline
    assert "'data-ctip':!r.label||r.label===r.name?r.name:undefined" in timeline


def test_list_phone_card_wraps_large_supervision_team_without_changing_day_bar():
    """Schedule List phone cards (.dt-card-props) wrap side-by-side supervision teams onto further lines with
    non-shrinking member rows so every name stays whole inside the card, while base .team-box.row and Day bar
    (.sd-bar > .team-box) keep single-line nowrap clipping intact."""
    raw = (SRC.parent / 'public/assets/schedule_teams.css').read_text(encoding='utf-8')
    css = re.sub(r'/\*.*?\*/', '', raw, flags=re.S)
    rules = [(s.strip(), b.strip()) for s, b in re.findall(r'([^{}]+)\{([^{}]*)\}', css)]

    def decls_for(target):
        matched = []
        for selector, body in rules:
            parts = [re.sub(r'\s+', ' ', p.strip()) for p in selector.split(',')]
            if target in parts:
                matched.extend(d.strip() for d in body.split(';') if d.strip())
        return matched

    # Base side-by-side team and Day bar stay single-line and clip on purpose.
    assert 'flex-wrap:nowrap' in decls_for('.team-box.row'), decls_for('.team-box.row')
    assert 'flex-wrap:nowrap' in decls_for('.team-box.row>.tm-kids'), decls_for('.team-box.row>.tm-kids')
    assert 'overflow:hidden' in decls_for('.sd-bar>.team-box'), decls_for('.sd-bar>.team-box')
    assert not any('.sd-bar' in sel and 'flex-wrap:wrap' in body for sel, body in rules), rules

    # List card (.dt-card-props) wraps both the team container and its trainee list, keeping rows whole inside the card.
    card_team = decls_for('.dt-card-props .team-box.row')
    card_kids = decls_for('.dt-card-props .team-box.row>.tm-kids')
    card_row = decls_for('.dt-card-props .team-box.row .tm-row')
    assert 'flex-wrap:wrap' in card_team, card_team
    assert 'flex-wrap:wrap' in card_kids and 'max-width:100%' in card_kids, card_kids
    assert 'flex:0 0 auto' in card_row and 'max-width:100%' in card_row, card_row


def test_phone_setup_guide_keeps_done_actions_in_flow_and_wraps_health_rows():
    """On phone viewports (<= 720px), Setup guide keeps completed-step Review actions in normal flex flow
    (never absolutely positioned over the step title) and lets Data health rows wrap cleanly."""
    css = (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')

    assert '.setup-step.done .setup-body{flex-direction:row;align-items:center;justify-content:space-between;gap:var(--space-2)}' in css
    assert '--space-2:8px' in css
    assert '.setup-step.done .setup-body .actions{position:static;transform:none;flex:none;margin-left:auto}' in css
    assert '.health-list li{flex-wrap:wrap}' in css
    assert '.health-list li>div{min-width:0;flex:1 1 200px}' in css


def test_configuration_is_desktop_only_on_a_phone_in_one_place():
    """Configuration is desktop-only on a phone except for the billing-only Plan & billing page."""
    app = (SRC / 'app.ts').read_text(encoding='utf-8')
    kinds = (SRC / 'config_kinds.ts').read_text(encoding='utf-8')
    route = re.search(r"\n  configuration:\{title:'Configuration',[^\n]*", app).group(0)
    assert "phone:()=>billingOnly()" in route, route
    assert "for(const kind of !inPalette('configuration')?[]:configSections()" in app
    assert 'const sections=configSections();' in app
    for gone in ('isPhoneConfigKind', 'configurationFitsPhone', 'shownConfigSections', 'desktopOnly:', 'desktopOnly?'):
        assert gone not in kinds and gone not in app, gone


def test_design_records_desktop_only_configuration_and_p75_page_budgets():
    """DESIGN.md states the owner phone scope (all Configuration desktop-only) in both scope sections and the
    engineering standard's p75 page budgets (LCP < 2.5 s, INP < 200 ms)."""
    design = (SRC.parents[2] / 'DESIGN.md').read_text(encoding='utf-8')
    agents = (SRC.parents[2] / 'AGENTS.md').read_text(encoding='utf-8')
    flat = ' '.join(design.split())
    scope = ' '.join(design.split('### Scope for the current phase', 1)[1].split('\n## ', 1)[0].split())
    phone = ' '.join(design.split('### Phone scope', 1)[1].split('\n## ', 1)[0].split())
    assert 'Configuration, rules authoring and auto-scheduling are desktop-only' in scope, scope
    assert 'form and list Configuration' not in flat
    assert 'Configuration › Auto-schedule & scoring' not in scope
    assert 'Configuration › Auto-schedule & scoring' not in phone
    assert 'all of Configuration' in phone
    assert re.search(r'p75[^.]*LCP < 2\.5 s[^.]*INP < 200 ms', flat), 'DESIGN.md must record the p75 LCP/INP budgets'
    assert ('Phone view covers daily essentials only (schedule, duties/colleagues, inbox/announcements, requests/swaps, '
            'calendar sync); configuration, rules authoring and auto-scheduling are desktop-only (billing-only accounts may open Plan & billing on a phone).') in agents


def _parse_css_rules(raw: str) -> list[tuple[str | None, str, dict[str, str]]]:
    """Return top-level and single-nested @media rules in source order as (media_query, selector, declarations)."""
    css = re.sub(r'/\*.*?\*/', '', raw, flags=re.S)
    rules: list[tuple[str | None, str, dict[str, str]]] = []
    pos, length = 0, len(css)

    def parse_decls(body: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for item in body.split(';'):
            if ':' in item:
                prop, val = item.split(':', 1)
                out[prop.strip()] = re.sub(r'\s+', ' ', val.strip())
        return out

    def parse_block(text: str, media: str | None) -> None:
        i, n = 0, len(text)
        while i < n:
            while i < n and text[i] in ' \t\r\n;':
                i += 1
            if i >= n:
                break
            brace = text.find('{', i)
            semi = text.find(';', i)
            if brace == -1:
                break
            if semi != -1 and semi < brace:
                i = semi + 1
                continue
            header = re.sub(r'\s+', ' ', text[i:brace].strip())
            depth, j = 1, brace + 1
            while j < n and depth > 0:
                depth += {'{': 1, '}': -1}.get(text[j], 0)
                j += 1
            body = text[brace + 1:j - 1]
            if header.startswith('@media'):
                parse_block(body, header)
            elif header.startswith('@layer'):
                parse_block(body, media)
            elif not header.startswith('@'):
                decls = parse_decls(body)
                for sel in header.split(','):
                    s = re.sub(r'\s+', ' ', sel.strip())
                    if s:
                        rules.append((media, s, decls))
            i = j

    parse_block(css[pos:length], None)
    return rules


def test_phone_topbar_page_actions_cascade_prevents_overlap_at_large_text():
    """Issue 313: the desktop .page-actions flex:1 1 auto rule must never override the phone (<=720px) flex:none rule;
    phone top-bar controls stay non-shrinking at 44px, icon-only actions use safe flex-end, the title yields via
    min-width:0, and narrow widths (<=300px, e.g. 195 CSS px at 200% zoom) wrap actions cleanly onto row 2
    with single-line ellipsis truncation on row 1."""
    raw = (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')
    rules = _parse_css_rules(raw)

    # Desktop base rule keeps flexible right-aligned actions; no later unconditional .page-actions rule resets flex
    # after any @media(max-width:720px) rule for .page-actions.
    unconditional_flex_indices = [
        idx for idx, (media, sel, decls) in enumerate(rules)
        if media is None and sel == '.page-actions' and 'flex' in decls
    ]
    phone_720_indices = [
        idx for idx, (media, sel, decls) in enumerate(rules)
        if media and 'max-width:720px' in media.replace(' ', '')
        and sel in ('.page-actions', '.topbar .page-actions', '.topbar .page-actions:not(:empty):not(:has(>:not(.icon-button)))')
        and 'flex' in decls
    ]
    assert unconditional_flex_indices, 'missing desktop base .page-actions flex rule'
    assert phone_720_indices, 'missing phone <=720px .page-actions flex rule'
    assert max(unconditional_flex_indices) < min(phone_720_indices), (
        f'unconditional .page-actions flex rule at index {max(unconditional_flex_indices)} '
        f'overrides phone rule at index {min(phone_720_indices)}'
    )

    # Effective phone (<=720px) cascade for icon-only .page-actions, .page-title, .mobile-menu, and direct .actions.
    def effective_decls(target_selectors: set[str], allowed_media: set[str | None]) -> dict[str, str]:
        out: dict[str, str] = {}
        for media, sel, decls in rules:
            norm_media = media.replace(' ', '') if media else None
            if norm_media in allowed_media and sel in target_selectors:
                out.update(decls)
        return out

    phone_media = {None, '@media(max-width:720px)'}
    icon_actions = effective_decls(
        {'.page-actions', '.topbar .page-actions', '.topbar .page-actions:not(:empty)',
         '.topbar .page-actions:not(:empty):not(:has(>:not(.icon-button)))'},
        phone_media,
    )
    assert icon_actions.get('flex') == 'none', icon_actions
    assert icon_actions.get('min-width') == 'auto', icon_actions
    assert icon_actions.get('overflow') == 'visible', icon_actions
    assert icon_actions.get('justify-content') == 'safe flex-end', icon_actions

    # Worded phone page-actions still move onto row 2 at full width.
    worded_actions = effective_decls({'.topbar .page-actions:has(>:not(.icon-button))'}, {'@media(max-width:720px)'})
    assert worded_actions.get('order') == '10', worded_actions
    assert worded_actions.get('flex') == '1 1 100%', worded_actions

    # Menu button and direct topbar actions stay non-shrinking; title takes remaining space with min-width:0.
    menu_decls = effective_decls({'.icon-button', '.mobile-menu', '.topbar .mobile-menu'}, phone_media)
    assert menu_decls.get('flex') == 'none', menu_decls
    direct_actions = effective_decls({'.topbar>.actions'}, {'@media(max-width:720px)'})
    assert direct_actions.get('flex') == 'none', direct_actions
    title_decls = effective_decls({'.page-title', '.topbar .page-title'}, phone_media)
    assert title_decls.get('flex') == '1 1 0', title_decls
    assert title_decls.get('min-width') == '0', title_decls
    title_h1 = effective_decls({'.page-title h1'}, phone_media)
    assert title_h1.get('overflow') == 'hidden', title_h1
    assert title_h1.get('-webkit-line-clamp') == '2', title_h1
    assert title_h1.get('min-width') == '0', title_h1

    # Narrow phone width (<=300px, covering 195 CSS px): wrap row 2 and truncate row 1 title cleanly.
    narrow_media = {'@media(max-width:300px)'}
    narrow_topbar = effective_decls({'.topbar:not(.has-planner)'}, narrow_media)
    assert narrow_topbar.get('flex-wrap') == 'wrap', narrow_topbar
    narrow_title = effective_decls({'.topbar:not(.has-planner) .page-title'}, narrow_media)
    assert narrow_title.get('min-width') == '0' and 'calc(100%' in narrow_title.get('flex', ''), narrow_title
    narrow_h1 = effective_decls({'.topbar:not(.has-planner) .page-title h1'}, narrow_media)
    assert narrow_h1.get('white-space') == 'nowrap', narrow_h1
    assert narrow_h1.get('overflow') == 'hidden', narrow_h1
    assert narrow_h1.get('text-overflow') == 'ellipsis', narrow_h1
    narrow_icon_actions = effective_decls(
        {'.topbar:not(.has-planner) .page-actions:not(:empty):not(:has(>:not(.icon-button)))'},
        narrow_media,
    )
    assert narrow_icon_actions.get('margin-left') == 'auto', narrow_icon_actions


def _extract_at_blocks(css: str, header_re: str) -> str:
    no_comments = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
    blocks = []
    for match in re.finditer(header_re + r'\s*\{', no_comments):
        depth, pos = 1, match.end()
        while pos < len(no_comments) and depth > 0:
            depth += {'{': 1, '}': -1}.get(no_comments[pos], 0)
            pos += 1
        blocks.append(no_comments[match.end():pos - 1])
    return '\n'.join(blocks)


def test_narrow_planner_main_keeps_focus_ring_padding_and_non_grid_resets_it():
    """Inner-scroller Schedule views at <=1100px stay in overflow:auto .planner-main, so focus-ring padding
    (--pad-top:4px; padding:var(--space-1)) and sticky legend bottom:-4px must apply unconditionally (not gated to
    min-width:1101px), while window-scrolling views at <=1100px reset overflow:visible and zero padding."""
    raw = (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')
    no_comments = re.sub(r'/\*.*?\*/', '', raw, flags=re.S)
    rules = _parse_css_rules(raw)

    base_main = {}
    base_legend = {}
    for media, sel, decls in rules:
        if media is None and sel == '.page-planner .planner-main':
            base_main.update(decls)
        if media is None and sel == '.page-planner .planner-main .view-legend':
            base_legend.update(decls)
    assert base_main.get('--pad-top') == '4px', base_main
    assert base_main.get('padding') == 'var(--space-1)', base_main
    assert base_main.get('overflow') == 'auto', base_main
    assert base_legend.get('bottom') == '-4px', base_legend

    # Focus-ring padding must not be hidden behind @media(min-width:1101px).
    gated_1101 = [
        (sel, decls) for media, sel, decls in rules
        if media and 'min-width:1101px' in media.replace(' ', '')
        and sel in ('.page-planner .planner-main', '.page-planner .planner-main .view-legend')
    ]
    assert not gated_1101, gated_1101

    # Non-inner-scroller Schedule views at <=1100px reset padding and overflow:visible for window scrolling.
    narrow_1100 = _extract_at_blocks(no_comments, r'@media\s*\(\s*max-width\s*:\s*1100px\s*\)')
    assert re.search(
        r'\.page-planner:not\(:has\([^{}]*\.wk-scroller[^{}]*\)\)\s+\.planner-main\{'
        r'[^{}]*overflow:visible;[^{}]*--pad-top:0px;[^{}]*padding:0;',
        narrow_1100,
    ), narrow_1100


def test_sign_in_details_have_a_bounded_table_cell_but_wrap_in_cards():
    raw = (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')
    rules = {sel: decls for media, sel, decls in _parse_css_rules(raw) if media is None}
    clip = rules['.dt-clip']
    assert clip['display'] == 'block' and clip['max-width'] != 'none'
    assert clip['overflow'] == 'hidden' and clip['text-overflow'] == 'ellipsis'
    for selector in ('.dt-wrap .dt-clip', '.dt-card-props .dt-clip'):
        assert rules[selector]['white-space'] == 'normal' and rules[selector]['overflow'] == 'visible'


def test_home_person_link_focus_rings_never_clip_in_truncate_or_recent_changes():
    """Inline person-link buttons inside clipping .truncate / .ov-change-text draw inside focus rings on desktop,
    standalone truncated person links keep single-line ellipsis without a clipping wrapper, and wrapped phone
    Home rows (<=600px / <=720px) restore overflow:visible and outer 2px focus rings."""
    raw = (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')
    no_comments = re.sub(r'/\*.*?\*/', '', raw, flags=re.S)
    rules = _parse_css_rules(raw)

    inside_ring_match = re.search(
        r':is\(([^{}]*\.truncate \.link-button[^{}]*\.ov-change-text \.link-button[^{}]*)\):focus-visible\{outline-offset:-2px\}',
        no_comments,
    )
    assert inside_ring_match, 'missing inside focus-ring rule for .truncate .link-button and .ov-change-text .link-button'

    standalone = [
        decls for media, sel, decls in rules
        if media is None and sel == '.link-button.person-link.truncate'
    ]
    assert standalone and standalone[-1].get('white-space') == 'nowrap', standalone

    desktop_need_link = [
        decls for media, sel, decls in rules
        if media is None and sel == '.home-need-text small.truncate .link-button.person-link:not(.pchip)'
    ]
    assert desktop_need_link and desktop_need_link[-1].get('overflow') == 'hidden', desktop_need_link
    assert desktop_need_link[-1].get('text-overflow') == 'ellipsis', desktop_need_link

    narrow_home = _extract_at_blocks(no_comments, r'@container\s+work\s*\(\s*max-width\s*:\s*600px\s*\)')
    assert re.search(
        r'\.home-need-text small\.truncate,\.home-need-items small\.truncate\{'
        r'[^{}]*white-space:normal;[^{}]*overflow:visible;[^{}]*text-overflow:clip',
        narrow_home,
    ), narrow_home
    assert re.search(
        r'\.home-need-text small\.truncate \.link-button\.person-link:not\(\.pchip\),'
        r'\.home-need-items small\.truncate \.link-button\.person-link:not\(\.pchip\)\{'
        r'[^{}]*overflow:visible;[^{}]*text-overflow:clip',
        narrow_home,
    ), narrow_home
    assert re.search(
        r'\.home-need-text small\.truncate \.link-button:focus-visible,'
        r'\.home-need-items small\.truncate \.link-button:focus-visible\{outline-offset:2px\}',
        narrow_home,
    ), narrow_home

    phone_recent = {}
    phone_recent_focus = {}
    for media, sel, decls in rules:
        norm = media.replace(' ', '') if media else ''
        if norm == '@media(max-width:720px)':
            if sel == '.ov-change-text':
                phone_recent.update(decls)
            if sel == '.ov-change-text .link-button:focus-visible':
                phone_recent_focus.update(decls)
    assert phone_recent.get('white-space') == 'normal', phone_recent
    assert phone_recent.get('overflow') == 'visible', phone_recent
    assert phone_recent.get('text-overflow') == 'clip', phone_recent
    assert phone_recent_focus.get('outline-offset') == '2px', phone_recent_focus


def test_web_sources_never_use_aria_description():
    """DESIGN.md forbids aria-description (ARIA 1.3 draft, weak screen-reader support, skipped by translation): use
    visible words, visually hidden text, or aria-describedby pointing to a visually hidden element instead."""
    offenders = []
    for path in sorted(SRC.glob('*.ts')):
        if path.name == 'generated.ts':
            continue
        text = path.read_text(encoding='utf-8')
        stripped = re.sub(r'/\*.*?\*/', lambda m: '\n' * m.group(0).count('\n'), text, flags=re.S)
        stripped = re.sub(r'(?m)(^|[^:\'"`\\])//.*$', r'\1', stripped)
        for m in re.finditer(r'aria-description', stripped):
            line = stripped.count('\n', 0, m.start()) + 1
            offenders.append(f'{path.name}:{line}')
    assert not offenders, (
        'Do not use aria-description in web sources (DESIGN.md; use aria-describedby or visually hidden text):\n'
        + '\n'.join(offenders)
    )


def test_phone_empty_state_actions_align_without_left_indent():
    """Below 600px, wrapped action buttons and action groups inside every .empty-state align to the start edge
    without a 48px left margin, matching .dt-none empty states."""
    css = (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')
    rules = _parse_css_rules(css)

    phone_button: dict[str, str] = {}
    phone_actions: dict[str, str] = {}
    for media, sel, decls in rules:
        norm = media.replace(' ', '') if media else ''
        if norm != '@media(max-width:600px)':
            continue
        parts = [re.sub(r'\s+', ' ', p.strip()) for p in sel.split(',')]
        if '.empty-state>.button' in parts:
            phone_button.update(decls)
        if '.empty-state>.actions' in parts:
            phone_actions.update(decls)

    assert phone_button.get('margin-left') == '0', phone_button
    assert phone_button.get('max-width') == '100%', phone_button
    assert phone_button.get('white-space') == 'normal', phone_button
    assert phone_actions.get('margin-left') == '0', phone_actions
    assert phone_actions.get('max-width') == '100%', phone_actions


def test_home_card_header_links_wrap_within_narrow_phone_cards():
    """On 320px phone viewports, .home-head action groups (.home-links inside .home-aside) wrap inside the card
    instead of forming a single nowrap strip wider than the 254px card content box."""
    css = (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')
    rules = _parse_css_rules(css)

    aside: dict[str, str] = {}
    aside_links: dict[str, str] = {}
    links: dict[str, str] = {}
    for media, sel, decls in rules:
        if media:
            continue
        parts = [re.sub(r'\s+', ' ', p.strip()) for p in sel.split(',')]
        if '.home-aside' in parts:
            aside.update(decls)
        if '.home-aside:has(.home-links)' in parts or '.home-aside.home-links' in parts:
            aside_links.update(decls)
        if '.home-links' in parts:
            links.update(decls)

    assert aside.get('max-width') == '100%', aside
    assert aside.get('min-width') == '0', aside
    assert aside_links.get('white-space') == 'normal', aside_links
    assert links.get('flex-wrap') == 'wrap', links
    assert links.get('max-width') == '100%', links


def test_no_entrance_starts_invisible():
    """A busy browser may go on painting an animation's first frame, so what it brings in must be readable there: an
    entrance starts at opacity .4 or more, never scaled away or moved by more than half its own size (a box that
    clips would hide it), and what floats over other content is never see-through. What leaves is removed, so it may."""
    css = (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')
    starts = {}
    for name, frames in re.findall(r'@keyframes\s+([\w-]+)\s*\{((?:[^{}]*\{[^{}]*\})+)\s*\}', css):
        for at, body in re.findall(r'([^{}]+)\{([^{}]*)\}', frames):
            if {'from', '0%'} & {a.strip() for a in at.split(',')}:
                starts[name] = body
    assert {'fade-in', 'pop', 'pv-pop', 'sheet-in'} <= set(starts), starts.keys()
    for path in SRC.glob('*.ts'):  # element.animate([first frame, …])
        for i, frame in enumerate(re.findall(r'\.animate\(\s*\[\s*\{([^{}]*)\}', path.read_text(encoding='utf-8'))):
            starts[f'{path.name} {i + 1}'] = frame
    hidden = {name: body for name, body in starts.items()
              if any(float(v) < .4 for v in re.findall(r'(?:opacity\s*:|scale\()\s*([\d.]+)', body)) or 'visibility:hidden' in body
              or any(float(v) > 50 for move in re.findall(r'translate[XY3d]*\(([^)]*)\)', body) for v in re.findall(r'([\d.]+)%', move))}
    assert not hidden, hidden
    floating = {'pop', 'pop-up', 'arrow-in', 'arrow-up', 'sheet-in', 'rk-in', 'rk-up', 'sel-in'}
    assert floating <= set(starts) and not [n for n in floating if 'opacity' in starts[n]]


def test_the_live_grid_is_true_without_its_animations():
    """Auto-schedule's live grid: a chip has its name from the start and one that leaves goes at once. Neither waits
    for an animation, which a busy browser may hold back."""
    live = (SRC / 'autoschedule_live.ts').read_text(encoding='utf-8')
    assert not re.findall(r"""textContent\s*=\s*(?:''|""|``)|el\(['"](?:b|span)['"],\s*\{[^{}]*\},\s*(?:''|"")\)\)""", live)
    ends = re.findall(r'\b(?:onfinish|oncancel)\s*=(?!=)\s*([^;]+);', live)
    assert ends and not [e for e in ends if '.remove()' in e or 'textContent' in e], ends
    assert not re.findall(r'''\.finished\b|addEventListener\(\s*['"`](?:finish|cancel|animationend|transitionend)''', live)
    assert 'transition' not in ''.join(re.findall(r'\.asl-(?:bar|step)[^{}]*\{([^{}]*)\}', (SRC.parent / 'public/assets/app.css').read_text(encoding='utf-8')))
    # Paper finishes script animations where they are made: a second module that starts any needs the same.
    assert [p.name for p in SRC.glob('*.ts') if '.animate(' in p.read_text(encoding='utf-8')] == ['autoschedule_live.ts']
    # Small text in boxes that clip: strong and nearly in place from the first frame, or half a line is all there is to read.
    starts = re.findall(r'\.animate\(\s*\[\s*\{([^{}]*)\}', live)
    assert starts and not [f for f in starts if any(float(v) < .6 for v in re.findall(r'opacity\s*:\s*([\d.]+)', f))
                           or any(float(v) > 20 for v in re.findall(r'([\d.]+)%', f))], starts
