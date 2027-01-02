"""Colours come from tokens (DESIGN.md: "Tokens first; components use tokens only"; audit X-05, X-26, X-32).

Source scans of the app's linked stylesheets: every hex colour lives in a token block, so a rule written after them cannot keep a light-only
literal that stays the same in dark mode; the dark tokens written twice (the explicit [data-theme=dark] block and the
prefers-color-scheme copy for "system") stay identical; and badges have exactly one tone vocabulary (dom.ts Tone)."""
import math
import re
from pathlib import Path

import pytest

from .test_forced_colors import _forced_color_blocks, _parse_rules
from .test_theme_colour_tokens_guard import _strip_css_comments

pytestmark = pytest.mark.invariant(guards=("apps/web/public/",))
ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / 'apps/web/public'
SHEETS = {href: (PUBLIC / href.lstrip('/')).read_text(encoding='utf-8')
          for href in re.findall(r'<link\b[^>]*href="(/assets/[^"?]+\.css)"', (PUBLIC / 'index.html').read_text(encoding='utf-8'))}
for _lazy in ('bulk_sheet.css', 'export_print.css', 'fairness.css', 'feedback.css', 'score_check_audit.css'):
    SHEETS[f'/assets/{_lazy}'] = (PUBLIC / 'assets' / _lazy).read_text(encoding='utf-8')
CSS = SHEETS['/assets/app.css']
ALL_CSS = '\n'.join(SHEETS.values())
DOM = (ROOT / 'apps/web/src/dom.ts').read_text(encoding='utf-8')
HEX = re.compile(r'#[0-9a-fA-F]{3,8}\b')


def block(start):
    """The text of the `{…}` block that opens at the first `{` after `start` (balanced braces)."""
    i = CSS.index('{', CSS.index(start))
    depth = 0
    for j in range(i, len(CSS)):
        depth += {'{': 1, '}': -1}.get(CSS[j], 0)
        if depth == 0:
            return CSS[i + 1:j]
    raise AssertionError(f'unbalanced block after {start}')


def declarations(text):
    return sorted(d.strip() for d in text.replace('\n', '').split(';') if d.strip())


def test_the_two_dark_token_blocks_are_identical():
    explicit = block(':root[data-theme=dark]')
    system = block('@media (prefers-color-scheme:dark){:root:not([data-theme=light])')
    system = system[system.index('{') + 1:system.rindex('}')]
    assert declarations(explicit) == declarations(system)


def hex_colours(text, start=0):
    """[(line, colours)] from `start` on. A comment holds none: an issue number such as "(#4569)" is no colour."""
    found = []
    for n, line in enumerate(_strip_css_comments(text[start:]).splitlines(), text[:start].count('\n') + 1):
        # A mask's opaque stop is not a colour anyone sees (mask-image only reads alpha).
        literal = [h for h in HEX.findall(line) if not ('mask-image' in line and h == '#000')]
        if literal:
            found.append((n, literal))
    return found


def test_no_hex_colour_outside_the_token_blocks():
    tokens_end = CSS.index('/* ---------- Base ---------- */')
    offenders = [f'{path}:{n}: {", ".join(literal)}' for path, text in SHEETS.items()
                 for n, literal in hex_colours(text, tokens_end if path == '/assets/app.css' else 0)]
    assert not offenders, 'use a token from the :root blocks instead:\n' + '\n'.join(offenders)


def test_an_issue_number_in_a_comment_is_no_colour():
    assert hex_colours('/* scrolled the\n   window away (#4569). */\n.a{color:#4569}/* #abc */\n.b{color:var(--ink)}') == [(3, ['#4569'])]


def test_badges_have_one_tone_vocabulary():
    tones = re.search(r"export type Tone=([^;]+);", DOM).group(1)
    allowed = set(re.findall(r"'(\w+)'", tones))
    assert allowed == {'ok', 'warn', 'err', 'info', 'draft', 'neutral'}
    named = set(re.findall(r'\.badge\.([a-z]+)\b', ALL_CSS))
    # Any other .badge.<word> is a layout or kind class, never a second word for a tone.
    synonyms = {'success', 'warning', 'error', 'published', 'approved', 'covered', 'submitted', 'queued', 'gap',
                'failed', 'running', 'superseded', 'cancelled'}
    assert not named & synonyms, named & synonyms
    assert allowed - {'draft', 'neutral'} <= named | {'neutral'}


def test_all_css_vars_defined():
    """FE-04: a `var(--x)` with no definition computes to `initial` (square corners, no fill); every custom property used
    is declared in a linked stylesheet or set at run time by the client (`style.setProperty('--x', …)`)."""
    ts = ''.join(p.read_text(encoding='utf-8') for p in (ROOT / 'apps/web/src').glob('*.ts'))
    defined = set(re.findall(r'(--[\w-]+)\s*:', ALL_CSS)) | set(re.findall(r"""['"`](--[\w-]+)""", ts))
    used = set(re.findall(r'var\(\s*(--[\w-]+)', ALL_CSS))
    assert not used - defined, sorted(used - defined)


def _luminance(hex_colour):
    h = hex_colour.lstrip('#')
    channels = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    r, g, b = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a, b):
    x, y = sorted([_luminance(a), _luminance(b)])
    return (y + 0.05) / (x + 0.05)


def test_placeholder_text_is_4_5_to_1_on_every_field_background_in_both_themes():
    """QA-120 (WCAG 2.2 SC 1.4.3): placeholder text is information. The one ::placeholder rule reads a token, and that
    token is at least 4.5:1 on every surface a field is drawn on, in light and in both dark blocks."""
    rules = re.findall(r'(?:^|[}\s])::placeholder\{([^}]*)\}', ALL_CSS)
    assert len(rules) == 1, rules
    token = re.search(r'color:var\((--[\w-]+)\)', rules[0]).group(1)
    assert 'opacity:1' in rules[0]
    blocks = {'light': block(':root,.export-sheet'), 'dark': block(':root[data-theme=dark]'),
              'system dark': block('@media (prefers-color-scheme:dark){:root:not([data-theme=light])')}
    low = {}
    for theme, text in blocks.items():
        values = dict(re.findall(r'(--[\w-]+):(#[0-9A-Fa-f]{6})\b', text))
        for bg in ('--surface', '--subtle', '--sub', '--hover', '--bg'):
            ratio = _contrast(values[token], values[bg])
            if ratio < 4.5:
                low[f'{theme} {token} on {bg}'] = round(ratio, 2)
    assert not low, low


def test_the_chosen_segment_has_a_3_to_1_boundary_against_its_track_in_both_themes():
    """D-076 / X-1 (WCAG 2.2 SC 1.4.11): the selected option of every segmented control is told from its track by a
    boundary of at least 3:1, not by a background two shades apart. One rule draws it for every segmented control."""
    rules = re.findall(r'\.segmented button\[aria-checked=true\][^{]*\{([^}]*)\}', CSS)
    assert len(rules) == 1, rules
    token = re.search(r'inset 0 0 0 1px var\((--[\w-]+)\)', rules[0]).group(1)
    blocks = {'light': block(':root,.export-sheet'), 'dark': block(':root[data-theme=dark]'),
              'system dark': block('@media (prefers-color-scheme:dark){:root:not([data-theme=light])')}
    low = {}
    for theme, text in blocks.items():
        values = dict(re.findall(r'(--[\w-]+):(#[0-9A-Fa-f]{6})\b', text))
        for bg in ('--sub', '--surface'):  # the track, and the chosen option's own fill
            ratio = _contrast(values[token], values[bg])
            if ratio < 3:
                low[f'{theme} {token} on {bg}'] = round(ratio, 2)
    assert not low, low


def test_pressed_weekdays_and_property_grips_meet_3_to_1_in_both_themes():
    """D-059 (SC 1.4.11): a pressed weekday is told by its accent border, and the Properties drag grip (an operable icon)
    is drawn in a 3:1 token, on --surface in light and both dark blocks."""
    pressed = re.search(r'\.vs-days button\[aria-pressed=true\][^{]*\{[^}]*border-color:var\((--[\w-]+)\)', CSS).group(1)
    grip = re.search(r'\.vs-prop \.grip\{[^}]*color:var\((--[\w-]+)\)', CSS).group(1)
    blocks = {'light': block(':root,.export-sheet'), 'dark': block(':root[data-theme=dark]'),
              'system dark': block('@media (prefers-color-scheme:dark){:root:not([data-theme=light])')}
    low = {}
    for theme, text in blocks.items():
        values = dict(re.findall(r'(--[\w-]+):(#[0-9A-Fa-f]{6})\b', text))
        for token in (pressed, grip):
            ratio = _contrast(values[token], values['--surface'])
            if ratio < 3:
                low[f'{theme} {token}'] = round(ratio, 2)
    assert not low, low


def test_month_days_outside_the_range_read_at_4_5_to_1_in_both_themes():
    """WCAG 2.2 SC 1.4.3: a Month's days of the last or next month are told apart by their grey, their month word and
    their empty cells, never faded with opacity; their day number and month word take a token that keeps 4.5:1 on that
    grey (--sub) in light and in both dark blocks."""
    faded = [s for s, b in re.findall(r'([^{}]*\.mo-out[^{}]*)\{([^{}]*)\}', CSS) if 'opacity' in b]
    assert not faded, faded
    number = re.search(r'\.wk-day\.mo-out \.wk-day-top strong[^{]*\{color:var\((--[\w-]+)\)', CSS).group(1)
    word = re.search(r'\.wk-day-top>span:not\(\.wk-cov\)\{color:var\((--[\w-]+)\)', CSS).group(1)
    blocks = {'light': block(':root,.export-sheet'), 'dark': block(':root[data-theme=dark]'),
              'system dark': block('@media (prefers-color-scheme:dark){:root:not([data-theme=light])')}
    low = {}
    for theme, text in blocks.items():
        values = dict(re.findall(r'(--[\w-]+):(#[0-9A-Fa-f]{6})\b', text))
        for token in {number, word}:
            ratio = _contrast(values[token], values['--sub'])
            if ratio < 4.5:
                low[f'{theme} {token} on --sub'] = round(ratio, 2)
    assert not low, low


def test_more_icon_button_meets_3_to_1_and_dots_stroke_is_legible():
    """S-13 (WCAG 2.2 SC 1.4.11): More (⋯) icon buttons use a >= 3:1 foreground token in light and both dark blocks,
    and the dots glyph uses a stroke width thick enough to render solidly at 16 px."""
    icon_btn = re.search(r'\.icon-button\{[^}]*color:var\((--[\w-]+)\)', CSS).group(1)
    dt_more = re.search(r'\.dt-more\{[^}]*color:var\((--[\w-]+)\)', CSS).group(1)
    dots_stroke = float(re.search(r'\.icon\[data-icon=dots\]\{[^}]*stroke-width:([\d.]+)', CSS).group(1))
    assert dots_stroke >= 3.0, dots_stroke
    blocks = {'light': block(':root,.export-sheet'), 'dark': block(':root[data-theme=dark]'),
              'system dark': block('@media (prefers-color-scheme:dark){:root:not([data-theme=light])')}
    low = {}
    for theme, text in blocks.items():
        values = dict(re.findall(r'(--[\w-]+):(#[0-9A-Fa-f]{6})\b', text))
        for token in {icon_btn, dt_more}:
            for bg in ('--surface', '--subtle', '--sub'):
                ratio = _contrast(values[token], values[bg])
                if ratio < 3:
                    low[f'{theme} {token} on {bg}'] = round(ratio, 2)
    assert not low, low


@pytest.fixture(scope='module')
def asset_sheets():
    """Include styles loaded on demand, such as the shared Schedule and Rules workbench."""
    return {p.name: p.read_text(encoding='utf-8') for p in (PUBLIC / 'assets').glob('*.css')}


def theme_palettes():
    blocks = {'light': block(':root,.export-sheet'), 'dark': block(':root[data-theme=dark]'),
              'system dark': block('@media (prefers-color-scheme:dark){:root:not([data-theme=light])')}
    return {theme: dict(re.findall(r'(--[\w-]+):(#[0-9A-Fa-f]{6})\b', text)) for theme, text in blocks.items()}


@pytest.mark.parametrize('selector', ['.wb-grip', '.wb-ib.small'])
def test_workbench_grips_and_visibility_buttons_meet_3_to_1(asset_sheets, selector):
    """The hidden eye has both small and off, so check any override as well as the normal icon."""
    css = _strip_css_comments(asset_sheets['workbench.css'])
    rules = dict(_parse_rules(css))
    colors = [rules[selector]['color']]
    if selector == '.wb-ib.small':
        colors.append(rules.get('.wb-ib.off', {}).get('color', colors[0]))
    for theme, values in theme_palettes().items():
        for color in set(colors):
            token = re.fullmatch(r'var\((--[\w-]+)\)', color).group(1)
            for bg in ('--surface', '--hover'):
                assert _contrast(values[token], values[bg]) >= 3, (theme, selector, token, bg)


def test_workbench_open_tab_keeps_keyboard_focus_inside_the_clipped_strip(asset_sheets):
    css = _strip_css_comments(asset_sheets['workbench.css'])
    resets = [s for s, d in _parse_rules(css) if '.wb-tab' in s and 'outline' in d]
    assert resets == ['.wb-tab.is-open:not(:focus-visible)']
    assert '.wb-tab:focus-visible{outline-offset:-2px}' in css
    forced = dict(_parse_rules(''.join(_forced_color_blocks(css))))
    assert forced['.wb-tab:focus-visible']['outline-offset'] == '-2px!important'


def test_focus_visible_indicators_meet_3_to_1_in_both_themes():
    """WCAG 2.2 SC 1.4.11 / 2.4.7 / 2.4.13: every :focus-visible outline or stroke token meets >= 3:1 contrast on page
    surfaces in light and both dark blocks, and low-contrast --accent-ring is never used as a sole :focus-visible
    indicator (paired only with a >= 3:1 border or inset ring)."""
    palettes = theme_palettes()
    surfaces = ('--surface', '--bg', '--sub', '--hover')

    def low_contrast(token):
        return {f'{theme} {token} on {bg}': (0.0 if token not in pal else round(_contrast(pal[token], pal[bg]), 2))
                for theme, pal in palettes.items() for bg in surfaces
                if token not in pal or _contrast(pal[token], pal[bg]) < 3}

    css = re.sub(r'/\*.*?\*/', '', ALL_CSS, flags=re.S)
    expected = {'.wish-day:focus-visible', '.fx-hit:focus-visible+.fx-point', '.fx-link:focus-visible',
                '.fx-drow:focus-visible', '.fx-bar-col:focus-visible', '.rule-item:focus-visible'}
    seen = set()
    failures = []
    for raw_selector, body in re.findall(r'([^{}]+)\{([^{}]*)\}', css):
        selector = ' '.join(raw_selector.split())
        if ':focus-visible' not in selector:
            continue
        parts = {p.strip() for p in selector.split(',')}
        seen |= parts & expected
        decls = {}
        for part in body.split(';'):
            if ':' in part:
                prop, val = part.split(':', 1)
                decls[prop.strip().lower()] = val.strip()
        for prop in ('outline', 'outline-color', 'stroke'):
            val = decls.get(prop, '')
            for token in re.findall(r'var\(\s*(--[\w-]+)', val):
                bad = low_contrast(token)
                if bad:
                    failures.append(f'{selector} -> {prop}:{val} ({bad})')
        if 'var(--accent-ring)' in body:
            companion_tokens = []
            for prop in ('border-color', 'outline', 'outline-color', 'stroke', 'box-shadow'):
                companion_tokens.extend(t for t in re.findall(r'var\(\s*(--[\w-]+)', decls.get(prop, ''))
                                        if t != '--accent-ring')
            if not any(not low_contrast(t) for t in companion_tokens):
                failures.append(f'{selector} -> uses --accent-ring without a >=3:1 focus indicator ({body})')
    assert expected <= seen, f'missing expected :focus-visible selectors: {sorted(expected - seen)}'
    assert not failures, 'low-contrast :focus-visible indicators:\n' + '\n'.join(failures)


def _parse_rgb_or_composite(value: str, host_rgb: tuple[float, float, float]) -> tuple[float, float, float]:
    val = value.strip()
    if re.fullmatch(r'#[0-9A-Fa-f]{6}', val):
        return (int(val[1:3], 16), int(val[3:5], 16), int(val[5:7], 16))
    m = re.fullmatch(
        r'rgba?\(\s*([\d.]+)\s*[,\s]\s*([\d.]+)\s*[,\s]\s*([\d.]+)(?:\s*[,/]\s*([\d.]+%?))?\s*\)',
        val,
    )
    if not m:
        raise ValueError(f'unsupported colour value: {val!r}')
    fg = (float(m.group(1)), float(m.group(2)), float(m.group(3)))
    alpha_raw = m.group(4)
    if alpha_raw is None:
        return fg
    alpha = float(alpha_raw[:-1]) / 100.0 if alpha_raw.endswith('%') else float(alpha_raw)
    return tuple(fg[i] * alpha + host_rgb[i] * (1.0 - alpha) for i in range(3))


def _rgb_luminance(rgb: tuple[float, float, float]) -> float:
    channels = [c / 255.0 for c in rgb]
    r, g, b = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _rgb_contrast(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    lo, hi = sorted((_rgb_luminance(a), _rgb_luminance(b)))
    return (hi + 0.05) / (lo + 0.05)


def _rgb_to_lab(rgb: tuple[float, float, float]) -> tuple[float, float, float]:
    r, g, b = (c / 255.0 for c in rgb)
    r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in (r, g, b))
    xyz = (
        (0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047,
        0.2126 * r + 0.7152 * g + 0.0722 * b,
        (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883,
    )
    fx, fy, fz = (v ** (1 / 3) if v > 216 / 24389 else (24389 / 27 * v + 16) / 116 for v in xyz)
    return 116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)


def _de00(rgb1: tuple[float, float, float], rgb2: tuple[float, float, float]) -> float:
    (l1, a1, b1), (l2, a2, b2) = _rgb_to_lab(rgb1), _rgb_to_lab(rgb2)
    cb = (math.hypot(a1, b1) + math.hypot(a2, b2)) / 2
    g = 0.5 * (1 - math.sqrt(cb ** 7 / (cb ** 7 + 25 ** 7)))
    a1, a2 = (1 + g) * a1, (1 + g) * a2
    c1, c2 = math.hypot(a1, b1), math.hypot(a2, b2)
    h1, h2 = math.degrees(math.atan2(b1, a1)) % 360, math.degrees(math.atan2(b2, a2)) % 360
    dh = 0 if c1 * c2 == 0 else (h2 - h1 if abs(h2 - h1) <= 180 else h2 - h1 - 360 if h2 > h1 else h2 - h1 + 360)
    dl, dc, dhh = l2 - l1, c2 - c1, 2 * math.sqrt(c1 * c2) * math.sin(math.radians(dh / 2))
    lb, cbp = (l1 + l2) / 2, (c1 + c2) / 2
    hb = (
        h1 + h2
        if c1 * c2 == 0
        else (h1 + h2) / 2
        if abs(h1 - h2) <= 180
        else (h1 + h2 + 360) / 2
        if h1 + h2 < 360
        else (h1 + h2 - 360) / 2
    )
    t = (
        1
        - 0.17 * math.cos(math.radians(hb - 30))
        + 0.24 * math.cos(math.radians(2 * hb))
        + 0.32 * math.cos(math.radians(3 * hb + 6))
        - 0.20 * math.cos(math.radians(4 * hb - 63))
    )
    sl = 1 + 0.015 * (lb - 50) ** 2 / math.sqrt(20 + (lb - 50) ** 2)
    sc, sh = 1 + 0.045 * cbp, 1 + 0.015 * cbp * t
    rt = -2 * math.sqrt(cbp ** 7 / (cbp ** 7 + 25 ** 7)) * math.sin(math.radians(60 * math.exp(-((hb - 275) / 25) ** 2)))
    return math.sqrt((dl / sl) ** 2 + (dc / sc) ** 2 + (dhh / sh) ** 2 + rt * (dc / sc) * (dhh / sh))


def _weekend_token_issues(theme: str, wkend_raw: str, palette: dict[str, str]) -> list[str]:
    issues: list[str] = []
    is_dark = theme != 'light'
    limits = (
        {'--surface': (15.0, 5.5), '--bg': (20.0, 8.0)}
        if is_dark
        else {'--surface': (14.0, 3.5), '--bg': (10.0, 2.0)}
    )
    for host_tok, (min_delta, min_de) in limits.items():
        host = _parse_rgb_or_composite(palette[host_tok], (0.0, 0.0, 0.0))
        comp = _parse_rgb_or_composite(wkend_raw, host)
        max_delta = max(abs(comp[i] - host[i]) for i in range(3))
        de = _de00(comp, host)
        if max_delta < min_delta or de < min_de:
            issues.append(
                f'{theme} --wkend ({wkend_raw}) on {host_tok}: max channel delta {max_delta:.1f} (< {min_delta:.1f}) '
                f'or ΔE00 {de:.2f} (< {min_de:.2f})'
            )
        for fg_tok in ('--ink', '--ink-2', '--muted'):
            fg = _parse_rgb_or_composite(palette[fg_tok], comp)
            ratio = _rgb_contrast(fg, comp)
            if ratio < 4.5:
                issues.append(f'{theme} {fg_tok} on --wkend ({wkend_raw} over {host_tok}) = {ratio:.2f} < 4.50')
        ctrl = _parse_rgb_or_composite(palette['--control-line'], comp)
        ctrl_ratio = _rgb_contrast(ctrl, comp)
        if ctrl_ratio < 3.0:
            issues.append(f'{theme} --control-line on --wkend ({wkend_raw} over {host_tok}) = {ctrl_ratio:.2f} < 3.00')
    return issues


def test_weekend_tint_and_legend_swatch_are_visibly_distinct_and_readable_in_both_themes():
    """Issue 589 (D-195): --wkend is the single source of truth for weekend shading and its legend swatch, visibly
    distinct from --surface and --bg in light and both dark blocks, while keeping >= 4.5:1 AA text contrast and
    >= 3:1 control/swatch border contrast."""
    for required_rule in (
        '.lg-swatch.lg-weekend{background:var(--wkend)}',
        '.lg-swatch:is(.lg-weekend,.lg-today,.lg-outside){',
        ':is(.wk-day,:not(.wk-open)>.wk-cell,.rc-cell,.pg-day).weekend{background-color:var(--wkend)}',
        '.sg-grid .pg-cell.weekend{background:var(--wkend)}',
        '.tl-weekend{position:absolute;top:0;bottom:0;left:calc(var(--l)*1%);width:calc(var(--w)*1%);background:var(--wkend)}',
        '.coverage-table :is(th,td).weekend{background:var(--wkend)}',
        '.pg-day.weekend{background:var(--wkend)}',
        '.dp-day.weekend{background:var(--wkend);color:var(--muted);border-radius:0}',
        '.wish-day.weekend{background:var(--wkend)}',
        '.sw-week .weekend{background:var(--wkend)}',
        '.sw-week thead th.weekend{background:var(--wkend)}',
    ):
        assert required_rule in CSS, f'missing unified --wkend rule: {required_rule}'

    blocks = {
        'light': block(':root,.export-sheet'),
        'dark': block(':root[data-theme=dark]'),
        'system dark': block('@media (prefers-color-scheme:dark){:root:not([data-theme=light])'),
    }
    failures: list[str] = []
    palettes: dict[str, dict[str, str]] = {}
    for theme, text in blocks.items():
        if theme == 'system dark':
            text = text[text.index('{') + 1:text.rindex('}')]
        raw_tokens = {k.strip(): v.strip() for k, v in re.findall(r'(--[\w-]+)\s*:\s*([^;{}]+)', text)}
        palettes[theme] = raw_tokens
        assert '--wkend' in raw_tokens, f'missing --wkend in {theme} block'
        failures.extend(_weekend_token_issues(theme, raw_tokens['--wkend'], raw_tokens))
    assert not failures, 'Weekend token visibility/contrast failures:\n' + '\n'.join(failures)

    # Synthetic regression checks: faint overlays and unreadable fills must be rejected.
    assert _weekend_token_issues('dark', 'rgba(255,255,255,.03)', palettes['dark'])
    assert _weekend_token_issues('dark', palettes['dark']['--sub'], palettes['dark'])
    assert _weekend_token_issues('dark', '#4B5563', palettes['dark'])
    assert _weekend_token_issues('light', 'rgba(15,23,42,.035)', palettes['light'])
    assert _weekend_token_issues('light', '#FFFFFF', palettes['light'])


def test_audit_log_kind_chips_use_shared_badge_tones_only():
    """D-100: audit log categories in AUDIT_ACTION_CATALOGUE and AUDIT_NOUN use only the shared badge Tone palette
    (ok, warn, err, info, draft, neutral), render through dom.ts badge() without duty-* hues, and no off-palette
    audit badge tone classes exist in the stylesheet."""
    from packages.contracts.audit import AUDIT_ACTION_CATALOGUE, AUDIT_TONES

    tones = re.search(r"export type Tone=([^;]+);", DOM).group(1)
    allowed = set(re.findall(r"'(\w+)'", tones))
    assert AUDIT_TONES == allowed == {'ok', 'warn', 'err', 'info', 'draft', 'neutral'}

    bad_catalogue = {action: meta['colour'] for action, meta in AUDIT_ACTION_CATALOGUE.items()
                     if meta['colour'] not in allowed}
    assert not bad_catalogue, f'off-palette audit catalogue tones: {bad_catalogue}'

    app_ts = (ROOT / 'apps/web/src/app.ts').read_text(encoding='utf-8')
    home_ts = (ROOT / 'apps/web/src/home.ts').read_text(encoding='utf-8')
    audit_noun_block = app_ts[app_ts.index('const AUDIT_NOUN'):app_ts.index('const AUDIT_VERB')]
    noun_entries = re.findall(r"(\w+):\[(?:'[^']*'),\s*(?:'[^']*'),\s*'([^']*)'\]", audit_noun_block)
    assert noun_entries, 'AUDIT_NOUN entries not found'
    bad_nouns = {k: tone for k, tone in noun_entries if tone not in allowed}
    assert not bad_nouns, f'off-palette AUDIT_NOUN tones: {bad_nouns}'
    assert 'Record<string,[string,string,Tone]>' in audit_noun_block

    audit_feed_block = app_ts[app_ts.index('function auditFeed('):app_ts.index('async function auditPage(')]
    assert "badge(chip,colour,'audit-kind" in audit_feed_block
    assert 'duty-${colour}' not in audit_feed_block

    recent_block = home_ts[home_ts.index('function recentChanges('):]
    assert "badge(w.chip,w.colour,'audit-kind" in recent_block
    assert "class:'role-chip'" not in recent_block

    extra_badge_classes = set(re.findall(r'\.badge\.([a-z0-9-]+)', ALL_CSS)) - allowed - {'qualifier', 'rc-level', 'rt-att'}
    assert not extra_badge_classes, f'unexpected off-palette badge classes in CSS: {sorted(extra_badge_classes)}'
    assert '.audit-row .role-chip' not in ALL_CSS and '.ov-changes .role-chip' not in ALL_CSS


def waiting_styles(sheets):
    """(sheet, selector, declarations) of every rule for something that waits for an answer."""
    return [(name, s.strip(), b) for name, css in sheets.items()
            for s, b in re.findall(r'([^{}]*(?:\[aria-busy|\.page-behind)[^{}]*)\{([^{}]*)\}', _strip_css_comments(css))]


def pale(rules):
    return [(name, s) for name, s, b in rules if re.search(r'(?<![-\w])opacity\s*:', b)]


def test_what_waits_for_an_answer_stays_readable(asset_sheets):
    """#4700: a view, list or count still on screen while the next answer is read turns grey, never pale. In every
    stylesheet there is, those loaded with a page of their own and later ones too."""
    assert {'app.css', 'wb_schedule.css', 'wb_rules.css'} <= set(asset_sheets)
    rules = waiting_styles(asset_sheets)
    assert not pale(rules)
    for part in ('.schedule-view[aria-busy="true"]', '.dt-body[aria-busy="true"]', '.page-behind :is(.fix-pills', '.wg-pbody[aria-busy=true]'):
        assert any(part in s and 'filter:grayscale(1)' in b for _, s, b in rules), part
    assert pale(waiting_styles({'later.css': '.later[aria-busy=true] .name{opacity:.6}'})) == [('later.css', '.later[aria-busy=true] .name')]
