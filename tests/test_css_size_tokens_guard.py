"""Guard spacing, border-radius, and type-size token scales in linked stylesheets.

Verifies that:
- `apps/web/public/assets/app.css` defines the canonical `--space-*`, `--radius-*`
  (with `--r-*` aliases preserved), and `--text-*` token scales inside the `@layer base`
  `:root` token block, with monotonically ordered values and every scale token referenced.
- Neither `apps/web/public/assets/app.css` nor `apps/web/public/assets/schedule_teams.css`
  uses raw `px` literals outside the `:root` token block for:
  - spacing (`gap`, `row-gap`, `column-gap`, `padding*`, `margin*`)
  - border radii (`border-radius`, `border-*-radius`)
  - type sizes (`font-size`, `font` shorthand)
  while descending through `@layer`, `@media`, `@container`, and `@supports` blocks.
- Unitless `0`, relative units (`%`, `rem`, `em`, `vh`, `vw`), `env(...)`, and token-based
  `var(...)` / `calc(...)` expressions remain permitted.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import pytest

pytestmark = pytest.mark.invariant(guards=("apps/web/public/",))
ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / 'apps/web/public/assets'
APP_CSS_PATH = ASSETS / 'app.css'
TEAMS_CSS_PATH = ASSETS / 'schedule_teams.css'
LAZY_SCREEN_CSS_PATHS = tuple(
    ASSETS / name
    for name in ('bulk_sheet.css', 'export_print.css', 'fairness.css', 'feedback.css', 'score_check_audit.css')
)

TOKENS_SECTION_MARKER = '/* ---------- Base ---------- */'

EXPECTED_SPACE_SCALE: dict[str, str] = {
    '--space-0': '0px',
    '--space-px': '1px',
    '--space-0-5': '2px',
    '--space-1': '4px',
    '--space-1-5': '6px',
    '--space-2': '8px',
    '--space-2-5': '10px',
    '--space-3': '12px',
    '--space-3-5': '14px',
    '--space-4': '16px',
    '--space-4-5': '18px',
    '--space-5': '20px',
    '--space-6': '24px',
    '--space-7': '28px',
    '--space-8': '32px',
    '--space-9': '36px',
    '--space-10': '40px',
    '--space-12': '48px',
    '--space-14': '56px',
    '--space-16': '64px',
}

EXPECTED_RADIUS_SCALE: dict[str, str] = {
    '--radius-2xs': '2px',
    '--radius-xs': '4px',
    '--radius-sm': '6px',
    '--radius-md': '8px',
    '--radius-lg': '12px',
    '--radius-xl': '16px',
    '--radius-full': '999px',
}

EXPECTED_RADIUS_ALIASES: dict[str, str] = {
    '--r-xs': 'var(--radius-xs)',
    '--r-sm': 'var(--radius-sm)',
    '--r': 'var(--radius-md)',
    '--r-lg': 'var(--radius-lg)',
    '--r-xl': 'var(--radius-xl)',
    '--r-full': 'var(--radius-full)',
}

EXPECTED_TEXT_SCALE: dict[str, str] = {
    '--text-3xs': '10px',
    '--text-2xs': '11px',
    '--text-xs': '12px',
    '--text-sm': '13px',
    '--text-base': '14px',
    '--text-md': '15px',
    '--text-lg': '16px',
    '--text-xl': '18px',
    '--text-2xl': '20px',
    '--text-3xl': '22px',
    '--text-4xl': '24px',
    '--text-5xl': '28px',
}

SPACING_PROPS = frozenset({
    'gap', 'row-gap', 'column-gap',
    'padding', 'padding-top', 'padding-right', 'padding-bottom', 'padding-left',
    'padding-inline', 'padding-inline-start', 'padding-inline-end',
    'padding-block', 'padding-block-start', 'padding-block-end',
    'margin', 'margin-top', 'margin-right', 'margin-bottom', 'margin-left',
    'margin-inline', 'margin-inline-start', 'margin-inline-end',
    'margin-block', 'margin-block-start', 'margin-block-end',
})

RADIUS_PROPS = frozenset({
    'border-radius',
    'border-top-left-radius', 'border-top-right-radius',
    'border-bottom-left-radius', 'border-bottom-right-radius',
    'border-start-start-radius', 'border-start-end-radius',
    'border-end-start-radius', 'border-end-end-radius',
})

TYPE_PROPS = frozenset({'font-size', 'font'})

GUARDED_PROPS = SPACING_PROPS | RADIUS_PROPS | TYPE_PROPS

RAW_PX_RE = re.compile(r'(?<![\w-])(-?(?:\d+\.?\d*|\.\d+))px\b', re.I)


@dataclass(frozen=True)
class RawPxHit:
    label: str
    line: int
    layer: str | None
    at_rules: tuple[str, ...]
    selector: str
    prop: str
    value: str
    literals: tuple[str, ...]


def _strip_css_comments(css: str) -> str:
    return re.sub(r'/\*[\s\S]*?\*/', lambda m: '\n' * m.group(0).count('\n'), css)


def _iter_css_nodes(css: str, offset: int = 0):
    """Yield (kind, header, body, start_offset, end_offset) for CSS statements and blocks."""
    i, n = 0, len(css)
    while i < n:
        while i < n and css[i] in ' \t\r\n':
            i += 1
        if i >= n:
            break
        brace = css.find('{', i)
        semi = css.find(';', i)
        if semi != -1 and (brace == -1 or semi < brace):
            stmt = ' '.join(css[i:semi + 1].split())
            if stmt != ';':
                yield 'statement', stmt, '', offset + i, offset + semi + 1
            i = semi + 1
            continue
        if brace == -1:
            break
        header = ' '.join(css[i:brace].split())
        depth, j = 1, brace + 1
        while j < n and depth > 0:
            depth += {'{': 1, '}': -1}.get(css[j], 0)
            j += 1
        assert depth == 0, f'unbalanced braces starting near offset {offset + i}: {header!r}'
        yield 'block', header, css[brace + 1:j - 1], offset + i, offset + j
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


def _extract_root_tokens(css: str) -> dict[str, str]:
    clean = _strip_css_comments(css)
    marker_idx = css.index(TOKENS_SECTION_MARKER)
    tokens: dict[str, str] = {}

    def walk(text: str, offset: int) -> None:
        for kind, header, body, start, _ in _iter_css_nodes(text, offset):
            if kind == 'statement':
                continue
            body_offset = clean.index('{', start) + 1
            if header.startswith('@layer'):
                walk(body, body_offset)
                continue
            if start < marker_idx and header.startswith(':root,.export-sheet') and _is_token_only_declarations(body):
                for part in body.split(';'):
                    chunk = part.strip()
                    if ':' in chunk:
                        prop, val = chunk.split(':', 1)
                        key = prop.strip()
                        if key.startswith('--'):
                            tokens[key] = val.strip()

    walk(clean, 0)
    return tokens


def scan_raw_px_offenders(
    css: str,
    label: str,
    *,
    tokens_section_marker: str | None = None,
) -> list[RawPxHit]:
    """Return every raw `px` literal in spacing, radius, or font-size rules outside `:root` tokens."""
    clean = _strip_css_comments(css)
    marker_idx = css.index(tokens_section_marker) if tokens_section_marker else None
    hits: list[RawPxHit] = []

    def walk(text: str, offset: int, layer: str | None, at_rules: tuple[str, ...]) -> None:
        for kind, header, body, start, _ in _iter_css_nodes(text, offset):
            if kind == 'statement':
                continue
            body_offset = clean.index('{', start) + 1
            if header.startswith('@layer'):
                layer_name = header[len('@layer'):].strip() or None
                walk(body, body_offset, layer_name, at_rules)
                continue
            if header.startswith(('@media', '@container', '@supports')):
                walk(body, body_offset, layer, at_rules + (header,))
                continue
            if header.startswith('@'):
                continue

            in_tokens_zone = marker_idx is None or start < marker_idx
            if in_tokens_zone and header.startswith(':root') and _is_token_only_declarations(body):
                continue

            pos = 0
            for part in body.split(';'):
                chunk = part.strip()
                if ':' in chunk:
                    prop, val = chunk.split(':', 1)
                    prop_name = prop.strip().lower()
                    val_str = val.strip()
                    if prop_name in GUARDED_PROPS:
                        literals = tuple(f'{m.group(1)}px' for m in RAW_PX_RE.finditer(val_str))
                        if literals:
                            line_no = clean.count('\n', 0, body_offset + pos) + 1
                            hits.append(
                                RawPxHit(
                                    label=label,
                                    line=line_no,
                                    layer=layer,
                                    at_rules=at_rules,
                                    selector=header,
                                    prop=prop_name,
                                    value=val_str,
                                    literals=literals,
                                )
                            )
                pos += len(part) + 1

    walk(clean, 0, None, ())
    return hits


def test_root_defines_spacing_radius_and_type_token_scales():
    app_css = APP_CSS_PATH.read_text(encoding='utf-8')
    teams_css = TEAMS_CSS_PATH.read_text(encoding='utf-8')
    combined = '\n'.join([app_css, teams_css, *(p.read_text(encoding='utf-8') for p in LAZY_SCREEN_CSS_PATHS)])
    tokens = _extract_root_tokens(app_css)

    for scale_name, expected in (
        ('spacing', EXPECTED_SPACE_SCALE),
        ('radius', EXPECTED_RADIUS_SCALE),
        ('type', EXPECTED_TEXT_SCALE),
    ):
        prev = -1.0
        for name, expected_val in expected.items():
            assert tokens.get(name) == expected_val, (
                f'{scale_name} token {name} expected {expected_val!r}, got {tokens.get(name)!r}'
            )
            num = float(expected_val[:-2])
            assert num > prev, f'{scale_name} scale is not strictly increasing at {name}={expected_val}'
            prev = num
            assert f'var({name})' in combined, f'{scale_name} token {name} is defined but never referenced'

    for alias, target in EXPECTED_RADIUS_ALIASES.items():
        assert tokens.get(alias) == target, f'radius alias {alias} expected {target!r}, got {tokens.get(alias)!r}'


def test_linked_stylesheets_have_zero_raw_px_in_spacing_radius_and_font_size():
    offenders: list[RawPxHit] = []
    offenders.extend(
        scan_raw_px_offenders(
            APP_CSS_PATH.read_text(encoding='utf-8'),
            APP_CSS_PATH.name,
            tokens_section_marker=TOKENS_SECTION_MARKER,
        )
    )
    for path in (TEAMS_CSS_PATH, *LAZY_SCREEN_CSS_PATHS):
        offenders.extend(
            scan_raw_px_offenders(
                path.read_text(encoding='utf-8'),
                path.name,
            )
        )
    assert not offenders, (
        'Raw px literals found outside :root token block for spacing, border-radius, or font-size '
        '(use --space-*, --radius-*, or --text-* tokens):\n'
        + '\n'.join(
            f'{h.label}:{h.line} (layer={h.layer}, at={h.at_rules}): '
            f'{h.selector} {{ {h.prop}: {h.value} }} -> {", ".join(h.literals)}'
            for h in offenders[:40]
        )
    )


def test_size_tokens_guard_catches_synthetic_regressions_and_allows_valid_non_px():
    sample = """
    @layer reset, base, components, screens, states, utilities;
    @layer base {
      :root,.export-sheet {
        --space-0: 0px;
        --space-2: 8px;
        --space-3: 12px;
        --radius-md: 8px;
        --text-base: 14px;
      }
      /* ---------- Base ---------- */
      :root { font-size: var(--text-base); }
    }
    @layer components {
      .ok-tokens {
        padding: 0 var(--space-3);
        margin: 12vh auto 0;
        border-radius: var(--radius-md);
        font-size: var(--text-base);
      }
      .ok-relative {
        border-radius: 50%;
        padding-bottom: env(safe-area-inset-bottom);
        font-size: 1.0357rem;
        width: 240px;
        border: 1px solid var(--line);
      }
      .bad-pad { padding: 12px; }
      .bad-rad { border-radius: 8px; }
      .bad-fs { font-size: 14px; }
      .bad-font-shorthand { font: 600 14px var(--font); }
    }
    @layer screens {
      @media (max-width: 720px) {
        .bad-media-margin { margin-left: -4px; }
        .bad-calc { padding-bottom: calc(var(--bottom-actions-height, 0px) + 8px); }
      }
      @container work (max-width: 720px) {
        .bad-container-gap { gap: 6px; }
      }
    }
    """
    hits = scan_raw_px_offenders(sample, 'sample.css', tokens_section_marker=TOKENS_SECTION_MARKER)
    found = {(h.selector, h.prop, h.literals) for h in hits}
    assert found == {
        ('.bad-pad', 'padding', ('12px',)),
        ('.bad-rad', 'border-radius', ('8px',)),
        ('.bad-fs', 'font-size', ('14px',)),
        ('.bad-font-shorthand', 'font', ('14px',)),
        ('.bad-media-margin', 'margin-left', ('-4px',)),
        ('.bad-calc', 'padding-bottom', ('0px', '8px')),
        ('.bad-container-gap', 'gap', ('6px',)),
    }, hits
