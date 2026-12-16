"""Forced colours CSS contract checks (no browser).

Parses every `@media (forced-colors:active)` block in `apps/web/public/assets/app.css` and verifies that:
- only CSS system colour keywords (never hex literals or author CSS custom properties) appear in forced-colour rules;
- rule toggles, form switches and menu switch marks remain perceivable across on, off and disabled states;
- primary, solid, armed and disabled button labels keep readable system-colour foregrounds, backgrounds and borders;
- status dots and chips keep non-colour cues when author backgrounds are removed;
- collapsed navigation headings and group headers stay readable with visible borders;
- current page, tab and step markers use a dashed outline distinct from the solid focus outline.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_CSS = ROOT / 'apps/web/public/assets/app.css'
HEX = re.compile(r'#[0-9a-fA-F]{3,8}\b')
CUSTOM_VAR = re.compile(r'var\(\s*(--[\w-]+)\s*\)')
LAYOUT_TOKEN_PREFIXES = ('--space-', '--radius-', '--text-')
LAYOUT_ONLY_PROPS = {
    'gap', 'row-gap', 'column-gap',
    'padding', 'padding-top', 'padding-right', 'padding-bottom', 'padding-left',
    'padding-inline', 'padding-inline-start', 'padding-inline-end',
    'padding-block', 'padding-block-start', 'padding-block-end',
    'margin', 'margin-top', 'margin-right', 'margin-bottom', 'margin-left',
    'margin-inline', 'margin-inline-start', 'margin-inline-end',
    'margin-block', 'margin-block-start', 'margin-block-end',
    'border-radius', 'border-top-left-radius', 'border-top-right-radius',
    'border-bottom-left-radius', 'border-bottom-right-radius',
    'font-size',
}
SYSTEM_COLOURS = {
    'canvas', 'canvastext', 'buttonface', 'buttontext', 'buttonborder',
    'highlight', 'highlighttext', 'graytext', 'linktext', 'visitedtext',
    'activetext', 'field', 'fieldtext', 'mark', 'marktext', 'selecteditem',
    'selecteditemtext', 'accentcolor', 'accentcolortext',
    'transparent', 'currentcolor', 'inherit', 'none', 'initial', 'unset',
}
COLOUR_PROPS = {'color', 'background', 'background-color', 'border-color', 'outline-color',
                'border-top-color', 'border-right-color', 'border-bottom-color', 'border-left-color',
                'fill', 'stroke', 'accent-color'}


def _strip_comments(css: str) -> str:
    return re.sub(r'/\*.*?\*/', '', css, flags=re.S)


def _forced_color_blocks(css: str) -> list[str]:
    clean = _strip_comments(css)
    blocks = []
    for m in re.finditer(r'@media\s*\(\s*forced-colors\s*:\s*active\s*\)\s*\{', clean):
        depth = 1
        pos = m.end()
        while pos < len(clean) and depth > 0:
            depth += {'{': 1, '}': -1}.get(clean[pos], 0)
            pos += 1
        assert depth == 0, 'unbalanced @media (forced-colors:active) block'
        blocks.append(clean[m.end():pos - 1])
    return blocks


def _parse_rules(block_text: str) -> list[tuple[str, dict[str, str]]]:
    rules = []
    for raw_sel, raw_body in re.findall(r'([^{}]+)\{([^{}]*)\}', block_text):
        sel = ' '.join(raw_sel.split())
        decls: dict[str, str] = {}
        for item in raw_body.split(';'):
            if ':' in item:
                prop, val = item.split(':', 1)
                decls[prop.strip().lower()] = ' '.join(val.split())
        rules.append((sel, decls))
    return rules


def _all_forced_rules() -> list[tuple[str, dict[str, str]]]:
    blocks = _forced_color_blocks(APP_CSS.read_text(encoding='utf-8'))
    assert blocks, 'missing @media (forced-colors:active) rules in app.css'
    out = []
    for block in blocks:
        out.extend(_parse_rules(block))
    return out


def _split_top_level_commas(selector: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in selector:
        if ch in '([':
            depth += 1
        elif ch in ')]':
            depth -= 1
        if ch == ',' and depth == 0:
            parts.append(''.join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append(''.join(buf).strip())
    return parts


def _decls_matching(rules: list[tuple[str, dict[str, str]]], exact_selector: str) -> dict[str, str]:
    merged: dict[str, str] = {}
    for sel, decls in rules:
        if exact_selector in _split_top_level_commas(sel):
            merged.update(decls)
    return merged


def test_forced_colors_uses_only_system_colours():
    rules = _all_forced_rules()
    bad_tokens = []
    for sel, decls in rules:
        for prop, val in decls.items():
            if HEX.search(val):
                bad_tokens.append(f'{sel} -> {prop}: {val}')
            for var_name in CUSTOM_VAR.findall(val):
                # Theme-agnostic geometry tokens (--space-*, --radius-*, --text-*) may appear on layout properties only.
                if prop in LAYOUT_ONLY_PROPS and var_name.startswith(LAYOUT_TOKEN_PREFIXES):
                    continue
                bad_tokens.append(f'{sel} -> {prop}: {val}')
            if prop in COLOUR_PROPS:
                token = val.replace('!important', '').strip().lower()
                if token and token not in SYSTEM_COLOURS:
                    bad_tokens.append(f'{sel} -> {prop}: {val}')
    assert not bad_tokens, 'non-system colours in forced-colors rules:\n' + '\n'.join(bad_tokens)


def test_forced_colors_switches_cover_on_off_and_disabled_states():
    rules = _all_forced_rules()

    # Track and knob rules for form switches and rule toggles (input.switch).
    base = [d for s, d in rules if 'input.switch' in s and ':checked' not in s and ':disabled' not in s and '::after' not in s]
    assert base, 'missing base forced-colors rule for input.switch'
    merged_base = {k: v for d in base for k, v in d.items()}
    assert merged_base.get('forced-color-adjust') == 'none', merged_base
    assert 'buttontext' in merged_base.get('border', '').lower(), merged_base
    assert merged_base.get('background', '').lower() == 'canvas', merged_base

    knob = [d for s, d in rules if 'input.switch' in s and '::after' in s and ':checked' not in s and ':disabled' not in s]
    assert knob, 'missing base knob rule for input.switch::after'
    merged_knob = {k: v for d in knob for k, v in d.items()}
    assert merged_knob.get('background', '').lower() == 'buttontext', merged_knob
    assert merged_knob.get('top') == '1px' and merged_knob.get('left') == '1px', merged_knob

    checked = [d for s, d in rules if 'input.switch' in s and ':checked' in s and ':disabled' not in s and '::after' not in s]
    assert checked and any(d.get('background', '').lower() == 'highlight' for d in checked), checked
    checked_knob = [d for s, d in rules if 'input.switch' in s and ':checked::after' in s and ':disabled' not in s]
    assert checked_knob and any(d.get('background', '').lower() == 'highlighttext' for d in checked_knob), checked_knob

    disabled_off = [d for s, d in rules if 'input.switch' in s and ':disabled' in s and ':checked' not in s and '::after' not in s]
    assert disabled_off, 'missing disabled-off forced-colors rule for input.switch'
    assert any(d.get('border-color', '').lower() == 'graytext' and d.get('background', '').lower() == 'canvas' for d in disabled_off), disabled_off

    disabled_on = [d for s, d in rules if 'input.switch' in s and ':disabled' in s and ':checked' in s and '::after' not in s]
    assert disabled_on, 'missing disabled-on forced-colors rule for input.switch'
    assert any(d.get('border-color', '').lower() == 'graytext' and d.get('background', '').lower() == 'graytext' for d in disabled_on), disabled_on

    disabled_on_knob = [d for s, d in rules if 'input.switch' in s and ':disabled' in s and ':checked::after' in s]
    assert disabled_on_knob and any(d.get('background', '').lower() == 'canvas' for d in disabled_on_knob), disabled_on_knob

    # Menu switches (.switch-mark) also stay visible across off, on and disabled states.
    mark_base = [d for s, d in rules if '.switch-mark' in s and '[aria-checked=true]' not in s and ':disabled' not in s and '::after' not in s]
    assert mark_base, 'missing forced-colors rule for .switch-mark'
    assert any(d.get('forced-color-adjust') == 'none' and 'buttontext' in d.get('border', '').lower() for d in mark_base), mark_base
    mark_on = [d for s, d in rules if '.switch-mark' in s and '[aria-checked=true]' in s and ':disabled' not in s and '::after' not in s]
    assert mark_on and any(d.get('background', '').lower() == 'highlight' for d in mark_on), mark_on
    mark_dis = [d for s, d in rules if '.switch-mark' in s and ':disabled' in s and '::after' not in s]
    assert mark_dis and any('graytext' in d.get('border-color', '').lower() for d in mark_dis), mark_dis


def test_forced_colors_primary_and_armed_buttons_keep_readable_labels():
    rules = _all_forced_rules()

    primary_rest = [d for s, d in rules if '.button.primary' in s and ':hover' not in s and ':disabled' not in s and '[aria-busy=true]' not in s]
    assert primary_rest, 'missing forced-colors rule for .button.primary'
    merged = {k: v for d in primary_rest for k, v in d.items()}
    assert merged.get('forced-color-adjust') == 'none', merged
    assert merged.get('background', '').lower() == 'highlight', merged
    assert merged.get('color', '').lower() == 'highlighttext', merged
    assert 'buttontext' in merged.get('border', '').lower(), merged

    primary_hover = [d for s, d in rules if '.button.primary' in s and ':hover' in s]
    assert primary_hover, 'missing forced-colors hover rule for .button.primary'
    assert any(d.get('background', '').lower() == 'buttonface' and d.get('color', '').lower() == 'buttontext' for d in primary_hover), primary_hover

    primary_disabled = [d for s, d in rules if '.button.primary' in s and ':hover' not in s and ':is(:disabled,' in s]
    assert primary_disabled, 'missing forced-colors disabled rule for .button.primary'
    assert any(d.get('background', '').lower() == 'buttonface' and d.get('color', '').lower() == 'graytext' and d.get('border-color', '').lower() == 'graytext' for d in primary_disabled), primary_disabled

    primary_busy = [d for s, d in rules if '.button.primary[aria-busy=true]:disabled' in s]
    assert primary_busy and any(d.get('background', '').lower() == 'highlight' and d.get('color', '').lower() == 'highlighttext' for d in primary_busy), primary_busy

    armed = [d for s, d in rules if '.armed' in s]
    assert armed and any(d.get('forced-color-adjust') == 'none' and 'highlighttext' in d.get('color', '').lower() for d in armed), armed


def test_forced_colors_status_dots_and_collapsed_headings_stay_visible():
    rules = _all_forced_rules()

    # Solid active dots keep border + CanvasText fill; off dots use hollow GrayText ring; alert dots use Highlight.
    for sel_fragment in ('.status-dot::before', '.ops-tile.ok .ops-dot', '.connection::before', '.rc-dot', '.wk-dot', '.lg-dot', '.person-dot'):
        decls = _decls_matching(rules, sel_fragment)
        assert decls.get('forced-color-adjust') == 'none', f'{sel_fragment}: {decls}'
        assert 'canvastext' in decls.get('border', '').lower() or 'canvastext' in decls.get('border-color', '').lower(), f'{sel_fragment}: {decls}'
        assert decls.get('background', '').lower() == 'canvastext', f'{sel_fragment}: {decls}'

    for off_fragment in ('.status-dot.off::before', '.ct-status.off::before', '.rc-dot.none'):
        decls = _decls_matching(rules, off_fragment)
        assert decls.get('forced-color-adjust') == 'none', f'{off_fragment}: {decls}'
        assert decls.get('background', '').lower() == 'canvas', f'{off_fragment}: {decls}'
        assert 'graytext' in decls.get('border', '').lower(), f'{off_fragment}: {decls}'

    for alert_fragment in ('.nav-dot', '.connection.offline::before', '.ops-tile.err .ops-dot', '.note-item:not(.read)::before'):
        decls = _decls_matching(rules, alert_fragment)
        assert decls.get('forced-color-adjust') == 'none', f'{alert_fragment}: {decls}'
        assert decls.get('background', '').lower() == 'highlight', f'{alert_fragment}: {decls}'
        assert 'canvastext' in decls.get('border', '').lower(), f'{alert_fragment}: {decls}'

    badge_decls = _decls_matching(rules, '.badge')
    assert 'canvastext' in badge_decls.get('border', '').lower(), badge_decls

    # Collapsed sidebar rail headings and collapsed group headers remain readable with visible boundaries.
    rail_heading = _decls_matching(rules, '.shell[data-nav=rail] .sidebar:not(.peek) .nav-group-label')
    assert rail_heading.get('color', '').lower() == 'canvastext', rail_heading
    assert rail_heading.get('opacity') == '1', rail_heading
    assert 'canvastext' in rail_heading.get('border-bottom', '').lower(), rail_heading

    collapsed_group = [d for s, d in rules if '.group-toggle' in s and '[aria-expanded=false]' in s]
    assert collapsed_group and any('canvastext' in d.get('border-bottom', '').lower() for d in collapsed_group), collapsed_group
    group_base = [d for s, d in rules if '.group-toggle' in s and '[aria-expanded=false]' not in s]
    assert group_base and any(d.get('color', '').lower() == 'buttontext' for d in group_base), group_base


def test_forced_colors_current_item_dashed_outline_is_distinct_from_solid_focus():
    rules = _all_forced_rules()

    current_markers = (
        '[aria-current=page]',
        '[aria-current=step]',
        '.nav button.active',
        '.config-nav .button.active',
        '.tabs .button.active',
        '.rule-tabs [role=tab][aria-selected=true]',
        '.step-link.current',
        '.setup-step.current',
    )
    for marker in current_markers:
        matched = [d for s, d in rules if marker in s and ':focus-visible' not in s]
        assert matched, f'missing forced-colors current-item rule for {marker}'
        merged = {k: v for d in matched for k, v in d.items()}
        assert 'dashed' in merged.get('outline', '').lower() and 'highlight' in merged.get('outline', '').lower(), f'{marker}: {merged}'

    # Focus keeps a solid Highlight outline with positive offset, visually separate from the dashed current marker.
    focus_rules = [d for s, d in rules if ':focus-visible:not(#main)' in s]
    assert focus_rules, 'missing forced-colors :focus-visible rule'
    focus_merged = {k: v for d in focus_rules for k, v in d.items()}
    assert 'solid' in focus_merged.get('outline', '').lower() and 'highlight' in focus_merged.get('outline', '').lower(), focus_merged
    assert focus_merged.get('outline-offset', '').replace('!important', '').strip() == '2px', focus_merged

    # Focused current items keep a dashed inner border alongside the solid offset focus outline.
    focused_current = [d for s, d in rules if '[aria-current=page]' in s and ':focus-visible' in s]
    assert focused_current, 'missing focused current-item rule separating current cue from focus ring'
    assert any('dashed' in d.get('border', '').lower() and 'solid' in d.get('outline', '').lower() for d in focused_current), focused_current
