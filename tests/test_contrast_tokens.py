"""Mathematical contrast verification for shared stylesheet tokens and controls.

Parses the linked CSS stylesheets, resolves custom properties in light, explicit dark,
and system dark blocks (including alpha-composited rgba() and color-mix() expressions
plus opacity blending), and enforces WCAG 2.1 text (>= 4.5:1) and non-text (>= 3.0:1)
contrast thresholds on every meaningful text token, icon, mark, focus indicator, and
interactive control boundary.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_CSS_PATH = ROOT / 'apps/web/public/assets/app.css'
TEAMS_CSS_PATH = ROOT / 'apps/web/public/assets/schedule_teams.css'
LAZY_SCREEN_CSS_PATHS = tuple(
    ROOT / 'apps/web/public/assets' / name
    for name in ('bulk_sheet.css', 'export_print.css', 'fairness.css', 'feedback.css', 'score_check_audit.css')
)

APP_CSS = APP_CSS_PATH.read_text(encoding='utf-8')
TEAMS_CSS = TEAMS_CSS_PATH.read_text(encoding='utf-8')
LAZY_SCREEN_CSS = tuple((p.name, p.read_text(encoding='utf-8')) for p in LAZY_SCREEN_CSS_PATHS)
ALL_CSS = '\n'.join([APP_CSS, TEAMS_CSS, *(text for _, text in LAZY_SCREEN_CSS)])

NEUTRAL_SURFACES = ('--bg', '--surface', '--subtle', '--sub', '--hover', '--wkend')
ALL_HUES = tuple(sorted({
    m.group(1)
    for m in re.finditer(r'--([a-z0-9]+)-bg\s*:', APP_CSS)
    if f'--{m.group(1)}-ink:' in APP_CSS and f'.duty-{m.group(1)}{{' in APP_CSS
}))
RANK_HUES = tuple(h for h in ALL_HUES if h.startswith('rank'))
DUTY_AND_AREA_HUES = tuple(h for h in ALL_HUES if not h.startswith('rank'))


def _strip_comments(css: str) -> str:
    return re.sub(r'/\*.*?\*/', '', css, flags=re.S)


def _strip_non_theme_media(css: str) -> str:
    """Remove @media (forced-colors:...) and @media print blocks so light/dark rule inspection reads theme rules."""
    out: list[str] = []
    idx = 0
    pattern = re.compile(r'@media\s*(?:\(\s*forced-colors\s*:\s*active\s*\)|print)\s*\{')
    while idx < len(css):
        match = pattern.search(css, idx)
        if not match:
            out.append(css[idx:])
            break
        out.append(css[idx:match.start()])
        depth = 1
        pos = match.end()
        while pos < len(css) and depth > 0:
            depth += {'{': 1, '}': -1}.get(css[pos], 0)
            pos += 1
        idx = pos
    return ''.join(out)


def _extract_block(css: str, marker: str) -> str:
    start = css.index('{', css.index(marker))
    depth = 0
    for idx in range(start, len(css)):
        depth += {'{': 1, '}': -1}.get(css[idx], 0)
        if depth == 0:
            return css[start + 1:idx]
    raise AssertionError(f'unbalanced CSS block after {marker!r}')


def _parse_custom_properties(block_text: str) -> dict[str, str]:
    clean = _strip_comments(block_text)
    props: dict[str, str] = {}
    for match in re.finditer(r'(--[\w-]+)\s*:\s*([^;{}]+)', clean):
        props[match.group(1).strip()] = match.group(2).strip()
    return props


def _theme_tokens(css: str) -> dict[str, dict[str, str]]:
    light_block = _extract_block(css, ':root,.export-sheet')
    dark_block = _extract_block(css, ':root[data-theme=dark]')
    sys_outer = _extract_block(css, '@media (prefers-color-scheme:dark){:root:not([data-theme=light])')
    sys_block = sys_outer[sys_outer.index('{') + 1:sys_outer.rindex('}')]
    base_after = css[css.index('/* ---------- Base ---------- */'):]
    base_root = _extract_block(base_after, ':root{')

    light = _parse_custom_properties(light_block)
    light.update(_parse_custom_properties(base_root))

    dark = dict(light)
    dark.update(_parse_custom_properties(dark_block))
    dark.update(_parse_custom_properties(base_root))

    system_dark = dict(light)
    system_dark.update(_parse_custom_properties(sys_block))
    system_dark.update(_parse_custom_properties(base_root))

    return {'light': light, 'dark': dark, 'system_dark': system_dark}


def _hex_to_rgb(value: str) -> tuple[float, float, float]:
    raw = value.strip().lstrip('#')
    if len(raw) == 3:
        raw = ''.join(ch * 2 for ch in raw)
    return (int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16))


def _blend(fg: tuple[float, float, float], alpha: float, bg: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        fg[0] * alpha + bg[0] * (1.0 - alpha),
        fg[1] * alpha + bg[1] * (1.0 - alpha),
        fg[2] * alpha + bg[2] * (1.0 - alpha),
    )


def _split_top_level(text: str, sep: str = ',') -> list[str]:
    parts: list[str] = []
    depth = 0
    buf: list[str] = []
    for ch in text:
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
        if ch == sep and depth == 0:
            parts.append(''.join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append(''.join(buf).strip())
    return parts


def _resolve_color(
    expr: str,
    tokens: dict[str, str],
    host_rgb: tuple[float, float, float] | None = None,
    depth: int = 0,
) -> tuple[float, float, float]:
    """Resolve hex, var(), rgba(), rgb(), or color-mix(in srgb, ...) to composited sRGB."""
    if depth > 12:
        raise ValueError(f'excessive nesting resolving {expr!r}')
    val = expr.strip()

    if val.startswith('#'):
        return _hex_to_rgb(val)

    if val.startswith('var(') and val.endswith(')'):
        inner = val[4:-1].strip()
        args = _split_top_level(inner)
        var_name = args[0].strip()
        if var_name in tokens:
            return _resolve_color(tokens[var_name], tokens, host_rgb, depth + 1)
        if len(args) > 1:
            return _resolve_color(args[1], tokens, host_rgb, depth + 1)
        raise KeyError(f'undefined CSS token {var_name}')

    rgba_match = re.fullmatch(
        r'rgba?\(\s*([\d.]+)\s*[,\s]\s*([\d.]+)\s*[,\s]\s*([\d.]+)(?:\s*[,/]\s*([\d.]+%?))?\s*\)',
        val,
    )
    if rgba_match:
        rgb = (float(rgba_match.group(1)), float(rgba_match.group(2)), float(rgba_match.group(3)))
        alpha_raw = rgba_match.group(4)
        if alpha_raw is None:
            return rgb
        alpha = float(alpha_raw[:-1]) / 100.0 if alpha_raw.endswith('%') else float(alpha_raw)
        if alpha >= 1.0:
            return rgb
        if host_rgb is None:
            raise ValueError(f'host surface required to composite {val!r}')
        return _blend(rgb, alpha, host_rgb)

    if val.startswith('color-mix(') and val.endswith(')'):
        inner = val[len('color-mix('):-1].strip()
        parts = _split_top_level(inner)
        assert parts[0].lower() == 'in srgb', f'unsupported color-mix space: {parts[0]}'
        c1_raw, c2_raw = parts[1], parts[2]

        def parse_component(part: str) -> tuple[str, float | None]:
            match = re.match(r'^(.+?)\s+([\d.]+)%$', part)
            if match:
                return match.group(1).strip(), float(match.group(2)) / 100.0
            match_first = re.match(r'^([\d.]+)%\s+(.+)$', part)
            if match_first:
                return match_first.group(2).strip(), float(match_first.group(1)) / 100.0
            return part.strip(), None

        tok1, p1 = parse_component(c1_raw)
        tok2, p2 = parse_component(c2_raw)
        if p1 is None and p2 is None:
            p1, p2 = 0.5, 0.5
        elif p1 is None:
            p1 = 1.0 - p2  # type: ignore[operator]
        elif p2 is None:
            p2 = 1.0 - p1

        if tok2 == 'transparent':
            if host_rgb is None:
                raise ValueError(f'host surface required to composite {val!r}')
            rgb1 = _resolve_color(tok1, tokens, host_rgb, depth + 1)
            return _blend(rgb1, p1, host_rgb)
        if tok1 == 'transparent':
            if host_rgb is None:
                raise ValueError(f'host surface required to composite {val!r}')
            rgb2 = _resolve_color(tok2, tokens, host_rgb, depth + 1)
            return _blend(rgb2, p2, host_rgb)

        rgb1 = _resolve_color(tok1, tokens, host_rgb, depth + 1)
        rgb2 = _resolve_color(tok2, tokens, host_rgb, depth + 1)
        total = p1 + p2
        w1 = p1 / total
        return _blend(rgb1, w1, rgb2)

    raise ValueError(f'unsupported color expression: {val!r}')


def _relative_luminance(rgb: tuple[float, float, float]) -> float:
    channels = []
    for channel in rgb:
        s = channel / 255.0
        channels.append(s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _contrast_ratio(fg: tuple[float, float, float], bg: tuple[float, float, float]) -> float:
    l1, l2 = _relative_luminance(fg), _relative_luminance(bg)
    return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)


def _parse_rules(css: str) -> list[tuple[str, dict[str, str]]]:
    clean = _strip_non_theme_media(_strip_comments(css))
    parsed: list[tuple[str, dict[str, str]]] = []
    for match in re.finditer(r'([^{}@;]+)\{([^{}]*)\}', clean):
        selector = ' '.join(match.group(1).split())
        if not selector or selector in ('from', 'to') or re.fullmatch(r'\d+%', selector):
            continue
        decls: dict[str, str] = {}
        for item in match.group(2).split(';'):
            if ':' in item:
                prop, val = item.split(':', 1)
                decls[prop.strip().lower()] = val.strip()
        if decls:
            parsed.append((selector, decls))
    return parsed


def _find_decls(rules: list[tuple[str, dict[str, str]]], exact_selector: str, prop: str) -> list[str]:
    values: list[str] = []
    for selector, decls in rules:
        parts = [p.strip() for p in _split_top_level(selector, ',')]
        if exact_selector in parts and prop in decls:
            values.append(decls[prop])
    return values


def _extract_paint_expr(prop: str, value: str) -> str:
    """Extract the color expression from border, border-color, box-shadow, outline, background, etc."""
    val = value.replace('!important', '').strip()
    if prop in ('color', 'border-color', 'border-top-color', 'border-bottom-color',
                'border-left-color', 'border-right-color', 'text-decoration-color',
                'stroke', 'fill'):
        return val
    if prop in ('background', 'background-color'):
        if 'repeating-linear-gradient(' in val:
            # Extract first color stop inside gradient
            inner = val[val.index('repeating-linear-gradient(') + len('repeating-linear-gradient('):]
            parts = _split_top_level(inner[:-1])
            stop = parts[1].strip()
            return re.sub(r'\s+[\d.]+(?:px|%)?(?:\s+[\d.]+(?:px|%)?)?$', '', stop).strip()
        if 'radial-gradient(' in val:
            # Solid track colour follows the final top-level comma (e.g. radial-gradient(...), var(--control-line))
            return _split_top_level(val)[-1].strip()
        return val
    if prop == 'box-shadow':
        for layer in _split_top_level(val):
            if 'inset' in layer or '0 0 0 1px' in layer:
                # Color is the var(...) or color-mix(...) at the end
                m = re.search(r'(color-mix\(.+\)|rgba?\([^)]+\)|var\([^)]+(?:\([^)]*\))?[^)]*\))\s*$', layer.strip())
                if m:
                    return m.group(1).strip()
    # Shorthand border / outline / text-decoration: pull out var(...) or color-mix(...) or rgba(...)
    m = re.search(r'(color-mix\(.+\)|rgba?\([^)]+\)|var\([^)]+(?:\([^)]*\))?[^)]*\))', val)
    if m:
        return m.group(1).strip()
    return val


def test_color_math_and_compositing_helpers():
    themes = _theme_tokens(APP_CSS)
    assert themes['dark'] == themes['system_dark']
    assert round(_contrast_ratio((0, 0, 0), (255, 255, 255)), 2) == 21.0
    assert round(_contrast_ratio((255, 255, 255), (255, 255, 255)), 2) == 1.0
    # Verify alpha compositing of 50% black on white -> rgb(127.5, 127.5, 127.5)
    half = _resolve_color('rgba(0, 0, 0, 0.5)', themes['light'], host_rgb=(255, 255, 255))
    assert all(abs(c - 127.5) < 0.01 for c in half)
    # Verify color-mix with transparent composites over host surface
    mixed = _resolve_color('color-mix(in srgb, #000000 50%, transparent)', themes['light'], host_rgb=(255, 255, 255))
    assert all(abs(c - 127.5) < 0.01 for c in mixed)


def test_every_meaningful_text_token_pair_meets_4_5_to_1_in_both_themes():
    themes = _theme_tokens(APP_CSS)
    failures: list[str] = []

    text_tokens = (
        '--ink', '--ink-2', '--muted', '--accent-text', '--accent-hover',
        '--ok-text', '--warn-text', '--err-text', '--info-text',
    )
    explicit_pairs = [
        ('--accent-ink', '--accent'),
        ('--accent-ink', '--accent-hover'),
        ('--accent-text', '--accent-soft'),
        ('--accent', '--accent-soft'),
        ('--ok-text', '--ok-soft'),
        ('--warn-text', '--warn-soft'),
        ('--err-text', '--err-soft'),
        ('--on-err', '--err-solid'),
        ('--info-text', '--info-soft'),
        ('--tip-ink', '--tip-bg'),
        ('--tip-warn', '--tip-bg'),
        ('--tip-err', '--tip-bg'),
        ('--bg', '--ink'),
        ('--muted-inverse', '--ink'),
        ('--err-line', '--ink'),
        ('--redact-ink', '--redact-label'),
    ]

    for theme_name, tokens in themes.items():
        for fg_tok in text_tokens:
            for bg_tok in NEUTRAL_SURFACES:
                bg = _resolve_color(f'var({bg_tok})', tokens)
                fg = _resolve_color(f'var({fg_tok})', tokens, host_rgb=bg)
                ratio = _contrast_ratio(fg, bg)
                if ratio < 4.5:
                    failures.append(f'{theme_name}: {fg_tok} on {bg_tok} = {ratio:.2f} < 4.50')

        for fg_tok, bg_tok in explicit_pairs:
            bg = _resolve_color(f'var({bg_tok})', tokens)
            fg = _resolve_color(f'var({fg_tok})', tokens, host_rgb=bg)
            ratio = _contrast_ratio(fg, bg)
            if ratio < 4.5:
                failures.append(f'{theme_name}: {fg_tok} on {bg_tok} = {ratio:.2f} < 4.50')

        # Selection bar hover surface: --sel-hover over --ink
        ink_bg = _resolve_color('var(--ink)', tokens)
        sel_hover_bg = _resolve_color('var(--sel-hover)', tokens, host_rgb=ink_bg)
        for fg_tok in ('--bg', '--muted-inverse', '--err-line'):
            fg = _resolve_color(f'var({fg_tok})', tokens, host_rgb=sel_hover_bg)
            ratio = _contrast_ratio(fg, sel_hover_bg)
            if ratio < 4.5:
                failures.append(f'{theme_name}: {fg_tok} on selection-bar hover = {ratio:.2f} < 4.50')

        # Heat table cells: --ink on heat-1..4 color-mix over --surface, --accent-ink on heat-5
        surf = _resolve_color('var(--surface)', tokens)
        ink_fg = _resolve_color('var(--ink)', tokens)
        for pct in (12, 26, 42, 55):
            heat_bg = _resolve_color(f'color-mix(in srgb,var(--accent) {pct}%,var(--surface))', tokens, host_rgb=surf)
            ratio = _contrast_ratio(ink_fg, heat_bg)
            if ratio < 4.5:
                failures.append(f'{theme_name}: --ink on heat {pct}% = {ratio:.2f} < 4.50')

        # Duty, area, and rank chip text pairs
        for hue in ALL_HUES:
            bg = _resolve_color(f'var(--{hue}-bg)', tokens)
            fg = _resolve_color(f'var(--{hue}-ink)', tokens, host_rgb=bg)
            ratio = _contrast_ratio(fg, bg)
            if ratio < 4.5:
                failures.append(f'{theme_name}: --{hue}-ink on --{hue}-bg = {ratio:.2f} < 4.50')

    assert not failures, 'Text contrast failures (< 4.5:1):\n' + '\n'.join(failures)


def test_every_meaningful_nontext_token_pair_meets_3_to_1_in_both_themes():
    themes = _theme_tokens(APP_CSS)
    failures: list[str] = []

    icon_and_edge_tokens = ('--control-line', '--muted', '--accent', '--ok', '--warn', '--err', '--info')
    soft_pairs = (
        ('--accent', '--accent-soft'),
        ('--ok', '--ok-soft'),
        ('--warn', '--warn-soft'),
        ('--err', '--err-soft'),
        ('--info', '--info-soft'),
    )

    for theme_name, tokens in themes.items():
        for tok in icon_and_edge_tokens:
            for bg_tok in NEUTRAL_SURFACES:
                bg = _resolve_color(f'var({bg_tok})', tokens)
                fg = _resolve_color(f'var({tok})', tokens, host_rgb=bg)
                ratio = _contrast_ratio(fg, bg)
                if ratio < 3.0:
                    failures.append(f'{theme_name}: {tok} on {bg_tok} = {ratio:.2f} < 3.00')

        for fg_tok, bg_tok in soft_pairs:
            bg = _resolve_color(f'var({bg_tok})', tokens)
            fg = _resolve_color(f'var({fg_tok})', tokens, host_rgb=bg)
            ratio = _contrast_ratio(fg, bg)
            if ratio < 3.0:
                failures.append(f'{theme_name}: {fg_tok} on {bg_tok} = {ratio:.2f} < 3.00')

        # Switch knob (--knob) on off track (--control-line), on track (--accent), disabled-on (--muted)
        knob = _resolve_color('var(--knob)', tokens)
        for track_tok in ('--control-line', '--accent', '--muted'):
            track = _resolve_color(f'var({track_tok})', tokens)
            ratio = _contrast_ratio(knob, track)
            if ratio < 3.0:
                failures.append(f'{theme_name}: --knob on {track_tok} = {ratio:.2f} < 3.00')

        # Menu switch-mark knob (--surface) on off track (--control-line) and on track (--accent)
        surf = _resolve_color('var(--surface)', tokens)
        for track_tok in ('--control-line', '--accent'):
            track = _resolve_color(f'var({track_tok})', tokens)
            ratio = _contrast_ratio(surf, track)
            if ratio < 3.0:
                failures.append(f'{theme_name}: switch-mark --surface on {track_tok} = {ratio:.2f} < 3.00')

        # Tooltip boundary: either --tip-bg itself or --tip-line has >= 3:1 against every neutral surface
        tip_bg = _resolve_color('var(--tip-bg)', tokens)
        tip_line_raw = tokens['--tip-line']
        for bg_tok in NEUTRAL_SURFACES:
            host = _resolve_color(f'var({bg_tok})', tokens)
            bg_ratio = _contrast_ratio(tip_bg, host)
            line_ratio = 0.0 if tip_line_raw == 'transparent' else _contrast_ratio(
                _resolve_color(tip_line_raw, tokens, host_rgb=host), host
            )
            if max(bg_ratio, line_ratio) < 3.0:
                failures.append(
                    f'{theme_name}: tooltip edge on {bg_tok} (bg={bg_ratio:.2f}, line={line_ratio:.2f}) < 3.00'
                )

        # Duty, area, and rank dots/marks on neutral surfaces and their own tint
        for hue in ALL_HUES:
            dot_tok = '--teal-c' if hue == 'teal' else f'--{hue}'
            dot_rgb = _resolve_color(f'var({dot_tok})', tokens)
            for bg_tok in ('--surface', '--sub', f'--{hue}-bg'):
                bg = _resolve_color(f'var({bg_tok})', tokens)
                ratio = _contrast_ratio(dot_rgb, bg)
                if ratio < 3.0:
                    failures.append(f'{theme_name}: {dot_tok} on {bg_tok} = {ratio:.2f} < 3.00')

    assert not failures, 'Non-text contrast failures (< 3.0:1):\n' + '\n'.join(failures)


def test_no_meaningful_rule_uses_faint_token():
    """The faint token is below 3:1 in light mode and must never paint icons, dots, borders, or text."""
    tokens_end = APP_CSS.index('/* ---------- Base ---------- */')
    offenders: list[str] = []
    for name, text, start in (
        ('app.css', APP_CSS, tokens_end),
        ('schedule_teams.css', TEAMS_CSS, 0),
        *((n, t, 0) for n, t in LAZY_SCREEN_CSS),
    ):
        clean = _strip_comments(text[start:])
        for line_no, line in enumerate(clean.splitlines(), text[:start].count('\n') + 1):
            if 'var(--faint)' in line:
                offenders.append(f'{name}:{line_no}: {line.strip()}')
    assert not offenders, 'Found --faint references outside token blocks:\n' + '\n'.join(offenders)


def test_meaningful_controls_icons_and_marks_use_compliant_tokens_in_both_themes():
    """Every checked interactive control boundary, icon, status dot, and mark resolves to >= 3:1 in both themes."""
    themes = _theme_tokens(APP_CSS)
    rules = _parse_rules(ALL_CSS)

    # (selector, property, host_surfaces, min_ratio)
    control_checks: list[tuple[str, str, tuple[str, ...], float]] = [
        # Inputs, selects, pickers, steppers, search boxes
        (':where(input:not([type=checkbox],[type=radio],[type=range],[type=file],[type=color],[type=hidden],[type=submit],[type=button],[type=reset]),select,textarea)', 'border', ('--surface', '--bg'), 3.0),
        ('.field input', 'border', ('--surface', '--bg'), 3.0),
        ('.field select', 'border', ('--surface', '--bg'), 3.0),
        ('.field textarea', 'border', ('--surface', '--bg'), 3.0),
        ('.pick-button', 'border', ('--surface', '--bg'), 3.0),
        ('.dt-search-wrap', 'border', ('--surface', '--bg'), 3.0),
        ('.stepper-box', 'border', ('--surface', '--bg'), 3.0),
        ('.field .date-box.range', 'border', ('--surface', '--bg'), 3.0),
        ('.cond-value', 'border', ('--surface', '--bg'), 3.0),
        ('.cond-value:hover', 'border-color', ('--surface', '--bg'), 3.0),
        ('.cond-root .cond-line select', 'border', ('--surface', '--bg'), 3.0),
        # Buttons, icon buttons, triggers, toggles
        ('.button', 'border', ('--surface', '--bg', '--sub'), 3.0),
        ('.button.danger', 'border-color', ('--surface', '--bg'), 3.0),
        ('.icon-button', 'border', ('--surface', '--bg', '--sub'), 3.0),
        ('.icon-button[aria-pressed=true]', 'border-color', ('--surface', '--accent-soft'), 3.0),
        ('button.is-open', 'border-color', ('--surface', '--accent-soft'), 3.0),
        ('.search-trigger', 'border', ('--subtle', '--surface'), 3.0),
        ('.search-trigger:hover', 'border-color', ('--subtle', '--surface'), 3.0),
        ('.auto-button[aria-expanded=true]', 'border-color', ('--surface', '--accent-soft'), 3.0),
        ('.dt-search-opt.on', 'border-color', ('--surface', '--accent-soft'), 3.0),
        ('.dt-tool.on', 'border-color', ('--surface', '--accent-soft'), 3.0),
        ('.rule-toolbar .dt-tool.on', 'border-color', ('--surface', '--accent-soft'), 3.0),
        ('.chip-toggle', 'border', ('--surface', '--bg'), 3.0),
        ('.chip-toggle[aria-pressed=true]', 'border-color', ('--surface', '--accent-soft'), 3.0),
        ('.g-reject[aria-pressed=true]', 'border-color', ('--surface', '--err-soft'), 3.0),
        ('.bulk-tile', 'border', ('--surface', '--bg'), 3.0),
        ('.sw-add', 'border', ('--surface', '--bg'), 3.0),
        ('.sw-add', 'color', ('--surface', '--bg'), 3.0),
        # Tabs, segmented controls, active nav
        ('.segmented', 'border', ('--surface', '--bg'), 3.0),
        ('.segmented button[aria-checked=true]', 'box-shadow', ('--sub', '--surface'), 3.0),
        ('.rule-tabs', 'border', ('--surface', '--bg'), 3.0),
        ('.rule-tabs [role=tab][aria-selected=true]', 'box-shadow', ('--sub', '--surface'), 3.0),
        ('.nav button.active', 'box-shadow', ('--subtle', '--surface'), 3.0),
        # Floating popovers and hovercards
        ('.popover', 'border', ('--surface', '--bg'), 3.0),
        ('.pop-arrow', 'border', ('--surface', '--bg'), 3.0),
        ('.hovercard', 'border', ('--surface', '--bg'), 3.0),
        # Interactive chips, pills, cards, badges
        ('.dt-chip', 'border', ('--surface', '--bg'), 3.0),
        ('.dt-chip:hover', 'border-color', ('--surface', '--bg'), 3.0),
        ('.dt-chip.group', 'border-color', ('--surface', '--accent-soft'), 3.0),
        ('.picker-chip', 'border', ('--surface', '--bg'), 3.0),
        ('.picker-chip:hover', 'border-color', ('--surface', '--bg'), 3.0),
        ('.date-chip', 'border', ('--surface', '--sub'), 3.0),
        ('button.tag-chip.suggest', 'border', ('--surface', '--bg'), 3.0),
        ('.sw-entry', 'border', ('--surface', '--bg'), 3.0),
        ('.rb-chip', 'border', ('--surface', '--bg'), 3.0),
        ('.ag-gap', 'border', ('--surface', '--bg'), 3.0),
        ('.ag-open', 'border', ('--surface', '--warn-soft'), 3.0),
        ('.ag-open.err', 'border-color', ('--surface', '--err-soft'), 3.0),
        ('.clash-mark', 'border', ('--surface', '--err-soft'), 3.0),
        ('.sr-day-box', 'border', ('--surface', '--bg'), 3.0),
        ('.wish-day', 'border', ('--surface', '--bg'), 3.0),
        ('.rule-card', 'border', ('--surface', '--bg'), 3.0),
        ('.sd-option', 'border', ('--surface', '--bg'), 3.0),
        ('.swatch', 'border', ('--surface', '--bg'), 3.0),
        ('.bm-pick', 'box-shadow', ('--surface', '--bg'), 3.0),
        ('.badge.rc-level', 'box-shadow', ('--surface', '--bg'), 3.0),
        ('.gt-count', 'border', ('--surface', '--sub'), 3.0),
        ('.pchip.others', 'border', ('--surface', '--subtle'), 3.0),
        ('.rp.all', 'border-color', ('--surface', '--sub'), 3.0),
        ('.rp.dotted', 'border-color', ('--surface',), 3.0),
        ('.rp.except', 'border-color', ('--surface', '--sub'), 3.0),
        ('.rp.group', 'border-color', ('--surface', re.search(r'\.rp\.group\{[^}]*background:var\((--[a-z0-9-]+)\)', APP_CSS).group(1)), 3.0),
        ('.rp.person', 'border-color', ('--surface', '--sky-bg'), 3.0),
        ('.rp.place', 'border-color', ('--surface', '--teal-bg'), 3.0),
        ('.team-box.box', 'border', ('--surface', '--sub'), 3.0),
        ('.team-box.tree>.tm-kids', 'border-inline-start', ('--surface', '--sub'), 3.0),
        # Status marks, dots, icons, swatches
        ('.rc-dot.none', 'box-shadow', ('--surface',), 3.0),
        ('.rc-dot.unchecked', 'background', ('--surface',), 3.0),
        ('.rota-status .dot', 'background', ('--sub', '--surface'), 3.0),
        ('.ct-status.off::before', 'background', ('--surface',), 3.0),
        ('.ov-link .icon', 'color', ('--surface',), 3.0),
        ('.pr-dot', 'background', ('--surface',), 3.0),
        ('.rb-chip>.icon', 'color', ('--surface',), 3.0),
        ('.bm-edit', 'text-decoration', ('--surface',), 3.0),
        ('.bm-arrow', 'color', ('--surface',), 3.0),
        ('.wk-cell.is-changed', 'box-shadow', ('--surface',), 3.0),
        ('.wk-cell.asl-changed', 'box-shadow', ('--surface',), 3.0),
        ('.sd-start-key', 'box-shadow', ('--surface', '--accent-soft'), 3.0),
        ('.cov-key', 'border', ('--surface',), 3.0),
        ('.cov-cell>.icon', 'color', ('--surface', '--wkend'), 3.0),  # a covered cell's tick, on its page or a weekend
        ('.cov-key.advisory', 'border-color', ('--surface',), 3.0),
        ('.cov-key.short', 'border-color', ('--surface', '--warn-soft'), 3.0),
        ('.cov-key.over', 'border-color', ('--surface', '--info-soft'), 3.0),
        ('.lg-swatch.lg-same', 'box-shadow', ('--surface', '--sub'), 3.0),
        ('.lg-swatch:is(.lg-weekend,.lg-today,.lg-outside)', 'box-shadow', ('--surface', '--bg', '--wkend'), 3.0),
        ('.lg-off', 'background', ('--surface',), 3.0),
        ('.tl-out', 'background', ('--surface',), 3.0),
        ('.tl-out', 'box-shadow', ('--surface',), 3.0),
        # Text status tokens that previously used --ok or --faint
        ('.cov-total .ok', 'color', ('--surface', '--subtle', '--ok-soft'), 4.5),
        ('.ra-words.ok', 'color', ('--surface', '--subtle', '--ok-soft'), 4.5),
        ('.bm-sep', 'color', ('--surface',), 4.5),
    ]

    failures: list[str] = []
    for selector, prop, hosts, threshold in control_checks:
        vals = _find_decls(rules, selector, prop)
        if not vals:
            failures.append(f'missing rule {selector!r} {{{prop}: ...}}')
            continue
        paint_expr = _extract_paint_expr(prop, vals[-1])
        for theme_name, tokens in themes.items():
            for host_tok in hosts:
                host_rgb = _resolve_color(f'var({host_tok})', tokens)
                try:
                    fg_rgb = _resolve_color(paint_expr, tokens, host_rgb=host_rgb)
                except Exception as exc:
                    failures.append(f'{theme_name} {selector} {prop}={paint_expr!r} on {host_tok}: {exc}')
                    continue
                ratio = _contrast_ratio(fg_rgb, host_rgb)
                if ratio < threshold:
                    failures.append(
                        f'{theme_name} {selector} ({prop}: {paint_expr}) on {host_tok} = {ratio:.2f} < {threshold:.2f}'
                    )

    assert not failures, 'Control/mark contrast failures:\n' + '\n'.join(failures)


def test_meaningful_controls_and_icons_do_not_fade_below_contrast_with_opacity():
    """Icons, carets, range fills, status rows, and disabled actions must not use opacity that drops contrast below threshold."""
    themes = _theme_tokens(APP_CSS)
    rules = _parse_rules(ALL_CSS)

    # Selectors that must NOT declare opacity < 1
    no_fade_selectors = (
        '.rc-lp-foot .button.is-disabled',
        '.history-list li.undone',
        '.sw-entry.sw-ended',
        '.sw-entry.sw-inactive',
        '.sw-add',
        '.dt-chip svg',
        '.dt-column-options .dt-col-caret',
        '.dt-sort:is(:hover,:focus-visible,.is-open) .dt-col-caret',
        '.rl-fill',
        '.toast .toast-close',
        '.export-preset::after',
        '.tl-bar.tl-rail::before',
        '.rb-stripe i',
    )
    failures: list[str] = []
    for selector in no_fade_selectors:
        opacities = _find_decls(rules, selector, 'opacity')
        for val in opacities:
            try:
                if float(val) < 1.0:
                    failures.append(f'{selector} sets opacity:{val} (< 1.0)')
            except ValueError:
                failures.append(f'{selector} sets non-numeric opacity:{val}')

    assert not failures, 'Opacity contrast failures:\n' + '\n'.join(failures)


def test_inverse_and_toast_focus_indicators_meet_3_to_1_in_both_themes():
    """Focus outlines on inverse bars and coloured toasts use currentColor so contrast stays >= 3:1 in both themes."""
    themes = _theme_tokens(APP_CSS)
    rules = _parse_rules(ALL_CSS)
    failures: list[str] = []

    sel_focus = _find_decls(rules, '.sel-act:focus-visible', 'outline')
    if not sel_focus or 'currentColor' not in sel_focus[-1]:
        failures.append(f'expected currentColor focus outline on .sel-act:focus-visible, got {sel_focus}')
    sel_clear_focus = _find_decls(rules, '.sel-clear:focus-visible', 'outline')
    if not sel_clear_focus or 'currentColor' not in sel_clear_focus[-1]:
        failures.append(f'expected currentColor focus outline on .sel-clear:focus-visible, got {sel_clear_focus}')
    toast_focus = _find_decls(rules, '.toast :is(.toast-close,.toast-action):focus-visible', 'outline')
    if not toast_focus or 'currentColor' not in toast_focus[-1]:
        failures.append(f'expected currentColor focus outline on toast controls, got {toast_focus}')

    for theme_name, tokens in themes.items():
        for label, fg_tok, bg_tok in (
            ('selection-bar default', '--bg', '--ink'),
            ('selection-bar primary', '--accent-ink', '--ink'),
            ('selection-bar danger', '--err-line', '--ink'),
            ('selection-bar armed', '--on-err', '--err-solid'),
            ('toast default', '--bg', '--ink'),
            ('toast error', '--on-err', '--err-solid'),
            ('toast warning', '--warn-text', '--warn-soft'),
        ):
            bg = _resolve_color(f'var({bg_tok})', tokens)
            fg = _resolve_color(f'var({fg_tok})', tokens, host_rgb=bg)
            ratio = _contrast_ratio(fg, bg)
            if ratio < 3.0:
                failures.append(f'{theme_name} focus {label} ({fg_tok} on {bg_tok}) = {ratio:.2f} < 3.00')

    assert not failures, 'Inverse/toast focus contrast failures:\n' + '\n'.join(failures)
