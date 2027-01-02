"""Guard against raw interface colour literals outside approved theme token blocks.

Scans every stylesheet under apps/web/public/assets/ and every authored TypeScript
module under apps/web/src/ (excluding generated contract output generated.ts):
- CSS rules outside the approved :root / dark theme token blocks must not embed raw
  #hex, rgb(), rgba(), hsl(), hsla(), hwb(), oklch(), oklab(), lch(), or lab() literals
  (with a narrow alpha-mask exception for #000 inside mask-image / -webkit-mask-image).
- Standalone print.css declares its own :root token block, defines every var() it uses,
  and maintains >= 4.5:1 WCAG AA ink contrast on paper and header surfaces.
- Authored TS modules must not hardcode raw colour literals; canvas redaction and
  branding icon-background swatches resolve shared tokens from :root.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.invariant(guards=("apps/web/public/",))
ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / 'apps/web/public/assets'
WEB_SRC = ROOT / 'apps/web/src'
APP_CSS_PATH = ASSETS / 'app.css'
PRINT_CSS_PATH = ASSETS / 'print.css'

HEX_COLOUR_RE = re.compile(r'(?<![\w-])#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})(?![\w-])')
FUNC_COLOUR_RE = re.compile(r'\b(?:rgba?|hsla?|hwb|oklch|oklab|lch|lab)\s*\(', re.I)
ALPHA_MASK_PROPS = frozenset({'mask-image', '-webkit-mask-image'})
TS_TOKEN_RE = re.compile(
    r"""(?P<str>'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`)|(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)"""
)


def _strip_css_comments(css: str) -> str:
    return re.sub(r'/\*[\s\S]*?\*/', lambda m: '\n' * m.group(0).count('\n'), css)


def _iter_css_blocks(css: str, offset: int = 0):
    """Yield (header, body, start_offset, end_offset) for top-level CSS blocks."""
    i, n = 0, len(css)
    while i < n:
        while i < n and css[i] in ' \t\r\n;':
            i += 1
        if i >= n:
            break
        brace = css.find('{', i)
        semi = css.find(';', i)
        if brace == -1:
            break
        if semi != -1 and semi < brace:
            i = semi + 1
            continue
        header = ' '.join(css[i:brace].split())
        depth, j = 1, brace + 1
        while j < n and depth > 0:
            depth += {'{': 1, '}': -1}.get(css[j], 0)
            j += 1
        yield header, css[brace + 1:j - 1], offset + i, offset + j
        i = j


def _is_token_only_declarations(body: str) -> bool:
    decls = [d.strip() for d in body.split(';') if d.strip()]
    if not decls:
        return False
    for decl in decls:
        if ':' not in decl:
            return False
        prop = decl.split(':', 1)[0].strip().lower()
        if not prop.startswith('--') and prop != 'color-scheme':
            return False
    return True


def _declaration_colour_literals(prop: str, value: str) -> list[str]:
    cleaned = value
    if prop in ALPHA_MASK_PROPS:
        # Alpha-only mask gradients read opacity, not pigment; allow opaque #000 stops only.
        cleaned = re.sub(r'(?<![\w-])#000(?![0-9a-fA-F\w-])', '', cleaned)
    hits = HEX_COLOUR_RE.findall(cleaned)
    hits.extend(m.group(0).rstrip('(').strip() + '(...)' for m in FUNC_COLOUR_RE.finditer(cleaned))
    return hits


def _scan_css_block_body(
    body: str,
    full_text: str,
    body_offset: int,
    label: str,
    *,
    allow_root_token_blocks: bool,
) -> list[str]:
    offenders: list[str] = []
    if '{' in body:
        for header, inner, start, _ in _iter_css_blocks(body, body_offset):
            if allow_root_token_blocks and header.startswith(':root') and '{' not in inner and _is_token_only_declarations(inner):
                continue
            inner_offset = full_text.index('{', start) + 1
            offenders.extend(
                _scan_css_block_body(inner, full_text, inner_offset, label, allow_root_token_blocks=allow_root_token_blocks)
            )
        return offenders

    pos = 0
    for part in body.split(';'):
        chunk = part.strip()
        if ':' in chunk:
            prop, val = chunk.split(':', 1)
            prop_name = prop.strip().lower()
            hits = _declaration_colour_literals(prop_name, val.strip())
            if hits:
                line_no = full_text.count('\n', 0, body_offset + pos) + 1
                offenders.append(f'{label}:{line_no}: {prop_name}: {", ".join(hits)}')
        pos += len(part) + 1
    return offenders


def _scan_css_blocks(
    text: str,
    full_text: str,
    offset: int,
    label: str,
    *,
    marker_idx: int | None,
) -> list[str]:
    offenders: list[str] = []
    for header, body, start, _ in _iter_css_blocks(text, offset):
        in_tokens_zone = marker_idx is None or start < marker_idx
        body_offset = full_text.index('{', start) + 1

        if header.startswith('@layer'):
            offenders.extend(
                _scan_css_blocks(body, full_text, body_offset, label, marker_idx=marker_idx)
            )
            continue

        if header.startswith('@media'):
            norm_media = re.sub(r'\s+', ' ', header)
            is_system_dark = in_tokens_zone and 'prefers-color-scheme:dark' in norm_media.replace(' ', '')
            offenders.extend(
                _scan_css_block_body(body, full_text, body_offset, label, allow_root_token_blocks=is_system_dark)
            )
            continue

        if header.startswith('@'):
            if '{' in body:
                offenders.extend(
                    _scan_css_block_body(body, full_text, body_offset, label, allow_root_token_blocks=False)
                )
            continue

        is_root_token_block = in_tokens_zone and header.startswith(':root') and _is_token_only_declarations(body)
        if is_root_token_block:
            continue

        offenders.extend(
            _scan_css_block_body(body, full_text, body_offset, label, allow_root_token_blocks=False)
        )
    return offenders


def scan_css_offenders(css: str, label: str, *, tokens_section_marker: str | None = None) -> list[str]:
    """Return every raw colour literal found outside approved :root / dark theme token blocks."""
    clean = _strip_css_comments(css)
    # The marker is a comment itself, so its place is counted in the text without comments, which is what is scanned.
    marker_idx = len(_strip_css_comments(css[:css.index(tokens_section_marker)])) if tokens_section_marker else None
    return _scan_css_blocks(clean, clean, 0, label, marker_idx=marker_idx)


def scan_ts_offenders(ts_source: str, label: str) -> list[str]:
    """Return every raw colour literal found inside string or template literals of a TS module."""
    offenders: list[str] = []
    for match in TS_TOKEN_RE.finditer(ts_source):
        literal = match.group('str')
        if not literal:
            continue
        hits = HEX_COLOUR_RE.findall(literal)
        hits.extend(m.group(0).rstrip('(').strip() + '(...)' for m in FUNC_COLOUR_RE.finditer(literal))
        if hits:
            line_no = ts_source.count('\n', 0, match.start()) + 1
            offenders.append(f'{label}:{line_no}: {", ".join(hits)}')
    return offenders


def _luminance(hex_value: str) -> float:
    raw = hex_value.strip().lstrip('#')
    if len(raw) == 3:
        raw = ''.join(ch * 2 for ch in raw)
    channels = [int(raw[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast_ratio(fg: str, bg: str) -> float:
    lo, hi = sorted((_luminance(fg), _luminance(bg)))
    return (hi + 0.05) / (lo + 0.05)


def test_stylesheets_keep_raw_colours_inside_token_blocks_only():
    sheets = sorted(ASSETS.glob('*.css'))
    assert sheets, 'expected stylesheets under apps/web/public/assets/'
    offenders: list[str] = []
    for path in sheets:
        marker = '/* ---------- Base ---------- */' if path.name == 'app.css' else None
        offenders.extend(scan_css_offenders(path.read_text(encoding='utf-8'), path.name, tokens_section_marker=marker))
    assert not offenders, 'Raw colour literals outside approved :root token blocks:\n' + '\n'.join(offenders)


def test_print_stylesheet_defines_all_tokens_and_meets_contrast():
    css = PRINT_CSS_PATH.read_text(encoding='utf-8')
    clean = _strip_css_comments(css)
    root_blocks = [body for header, body, _, _ in _iter_css_blocks(clean) if header == ':root' and _is_token_only_declarations(body)]
    assert len(root_blocks) == 1, 'print.css must declare a single :root token block'
    tokens = dict(re.findall(r'(--[\w-]+)\s*:\s*([^;]+)', root_blocks[0]))
    tokens = {k: v.strip() for k, v in tokens.items()}
    used = set(re.findall(r'var\(\s*(--[\w-]+)', clean))
    assert used, 'print.css must reference its :root tokens via var()'
    assert not (used - tokens.keys()), f'undefined var() tokens in print.css: {sorted(used - tokens.keys())}'
    assert _contrast_ratio(tokens['--print-ink'], tokens['--print-bg']) >= 4.5
    assert _contrast_ratio(tokens['--print-ink'], tokens['--print-head']) >= 4.5


def test_web_typescript_sources_contain_no_raw_interface_colour_literals():
    offenders: list[str] = []
    for path in sorted(WEB_SRC.glob('*.ts')):
        if path.name == 'generated.ts':
            continue
        offenders.extend(scan_ts_offenders(path.read_text(encoding='utf-8'), path.name))
    assert not offenders, 'Raw colour literals in authored TypeScript sources:\n' + '\n'.join(offenders)


def test_feedback_and_branding_resolve_tokens_from_root_stylesheet():
    app_css = APP_CSS_PATH.read_text(encoding='utf-8')
    light_block = app_css[app_css.index(':root,.export-sheet'):app_css.index(':root[data-theme=dark]')]
    dark_block = app_css[app_css.index(':root[data-theme=dark]'):app_css.index('@media (prefers-color-scheme:dark)')]

    feedback_src = (WEB_SRC / 'feedback.ts').read_text(encoding='utf-8')
    assert "cssToken('--redact-a')" in feedback_src
    assert '--redact-a:' in light_block

    branding_src = (WEB_SRC / 'branding_settings.ts').read_text(encoding='utf-8')
    assert 'cssToken(' in branding_src
    for tok in ('--icon-bg-light', '--icon-bg-accent', '--icon-bg-dark'):
        assert tok in branding_src
        m = re.search(rf'{re.escape(tok)}\s*:\s*(#[0-9a-fA-F]{{6}})\b', light_block)
        assert m, f'{tok} must be defined as a 6-digit hex token in app.css light :root'
        assert f'{tok}:' not in dark_block, f'{tok} must stay invariant across themes'

    all_css = '\n'.join(p.read_text(encoding='utf-8') for p in sorted(ASSETS.glob('*.css')))
    for tok in (
        '--sh-knob',
        '--sh-emblem',
        '--toast-close-hover',
        '--toast-action-hover',
        '--sel-hover',
        '--armed-bar',
        '--export-hatch',
        '--export-hatch-cross',
        '--export-hatch-dot',
    ):
        assert f'{tok}:' in light_block, f'missing {tok} in app.css :root'
        assert f'var({tok})' in all_css, f'unused {tok} across app stylesheets'


def test_guard_scanners_catch_synthetic_regressions_and_allow_alpha_masks():
    bad_css = """
    @layer base, screens;
    @layer base { :root{--ink:#0F172A} }
    @layer screens {
    .ok{color:var(--ink);-webkit-mask-image:linear-gradient(to right,#000 80%,transparent);mask-image:linear-gradient(to right,#000 80%,transparent)}
    .bad-hex{color:#123456}
    .bad-rgb{box-shadow:0 1px 2px rgb(0 0 0/.3)}
    .bad-rgba{background:rgba(127,127,127,.2)}
    .bad-hsl{border-color:hsl(180 50% 40%)}
    .bad-mask{mask-image:linear-gradient(to right,#123456 80%,transparent)}
    }
    """
    css_hits = scan_css_offenders(bad_css, 'sample.css')
    assert len(css_hits) == 5, css_hits
    assert any('#123456' in h and 'color' in h for h in css_hits)
    assert any('rgb(...)' in h for h in css_hits)
    assert any('rgba(...)' in h for h in css_hits)
    assert any('hsl(...)' in h for h in css_hits)
    assert any('mask-image' in h and '#123456' in h for h in css_hits)

    # The tokens end at their marker, however much comment stands before it.
    marker = '/* ---------- Base ---------- */'
    past_marker = f"/* {'a long comment ' * 40}*/\n:root{{--ink:#0F172A}}\n{marker}\n:root{{--late:#abcdef}}\n"
    [late] = scan_css_offenders(past_marker, 'sample.css', tokens_section_marker=marker)
    assert '#abcdef' in late

    sample_ts = """
    // Comment mentioning #abc is ignored
    /* rgb(0, 0, 0) in block comment is ignored */
    const ok = cssToken('--redact-a');
    const badHex = '#64748B';
    const badFunc = `rgba(127, 127, 127, .2)`;
    """
    ts_hits = scan_ts_offenders(sample_ts, 'sample.ts')
    assert len(ts_hits) == 2, ts_hits
    assert any('#64748B' in h for h in ts_hits)
    assert any('rgba(...)' in h for h in ts_hits)
