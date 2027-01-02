"""Guard CSS cascade layer structure and platform-only !important usage in linked stylesheets.

Verifies that:
- Linked app stylesheets (`app.css` and `schedule_teams.css`) declare the exact cascade layer
  order `@layer reset, base, components, screens, states, utilities;` before any style rules.
- No normal style rules are left unlayered at top level (unlayered rules override all `@layer`
  blocks in CSS Cascade Level 5).
- Every `!important` declaration in `app.css` belongs to one of the five platform-required
  categories:
  1. `hidden-attribute`: `[hidden]` display suppression
  2. `reduced-motion`: `@media (prefers-reduced-motion: reduce)` motion suppression
  3. `print`: `@media print` chrome suppression
  4. `forced-colors`: `@media (forced-colors: active)` high-contrast overrides
  5. `popover-script-position`: phone sheet overrides for inline coordinates/bounds set by script
- Theme token blocks (`:root`, `:root[data-theme=dark]`, system dark `@media`) stay inside
  `@layer base`, state overrides live in `@layer states`, and utility/target/forced-colour
  overrides live in `@layer utilities`.
"""
from __future__ import annotations

import re
from collections import Counter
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

EXPECTED_LAYER_ORDER = ('reset', 'base', 'components', 'screens', 'states', 'utilities')
EXPECTED_LAYER_STATEMENT = '@layer reset, base, components, screens, states, utilities;'

# Allowed script-positioned properties on .popover phone bottom sheets (set inline by placeNear()).
POPOVER_SCRIPT_PROPS = frozenset({'left', 'right', 'top', 'bottom', 'width', 'max-width', 'max-height'})

# Exact platform !important ratchet for app.css (may shrink, never grow or introduce new categories).
EXPECTED_IMPORTANT_COUNTS: dict[str, int] = {
    'hidden-attribute': 1,
    'reduced-motion': 4,
    'print': 8,
    'forced-colors': 5,
    'popover-script-position': 7,
}


@dataclass(frozen=True)
class ImportantHit:
    line: int
    layer: str | None
    at_rules: tuple[str, ...]
    selector: str
    prop: str
    value: str
    category: str | None


def _strip_css_comments(css: str) -> str:
    return re.sub(r'/\*[\s\S]*?\*/', lambda m: '\n' * m.group(0).count('\n'), css)


def _iter_css_nodes(css: str, offset: int = 0):
    """Yield (kind, header, body, start_offset, end_offset) for CSS statements and blocks.

    kind is 'statement' (for `;`-terminated at-rules) or 'block' (for `{...}` blocks).
    """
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


def _extract_layer_order(css: str) -> tuple[str, ...] | None:
    clean = _strip_css_comments(css)
    for kind, header, _, _, _ in _iter_css_nodes(clean):
        if kind == 'statement' and header.startswith('@layer '):
            body = header[len('@layer '):].rstrip(';').strip()
            return tuple(part.strip() for part in body.split(',') if part.strip())
    return None


def find_unlayered_rules(css: str) -> list[str]:
    """Return any top-level CSS blocks outside `@layer` (excluding `@font-face` and `@keyframes`)."""
    clean = _strip_css_comments(css)
    unlayered: list[str] = []
    for kind, header, _, start, _ in _iter_css_nodes(clean):
        if kind == 'statement':
            if header.startswith(('@layer ', '@charset ', '@import ')):
                continue
            line_no = clean.count('\n', 0, start) + 1
            unlayered.append(f'L{line_no}: {header}')
            continue
        if header.startswith(('@layer ', '@layer{', '@font-face', '@keyframes')):
            continue
        line_no = clean.count('\n', 0, start) + 1
        unlayered.append(f'L{line_no}: {header}')
    return unlayered


def _classify_important(at_rules: tuple[str, ...], selector: str, prop: str) -> str | None:
    norm_at = [re.sub(r'\s+', '', r).lower() for r in at_rules]
    if any('@media(forced-colors:active)' in r for r in norm_at):
        return 'forced-colors'
    if any('@media(prefers-reduced-motion:reduce)' in r for r in norm_at):
        return 'reduced-motion'
    if any(r == '@mediaprint' or r.startswith('@mediaprint') for r in norm_at):
        return 'print'
    if selector.strip() == '[hidden]' and prop == 'display':
        return 'hidden-attribute'
    if (
        any('@media(max-width:720px)' in r for r in norm_at)
        and '.popover' in selector
        and prop in POPOVER_SCRIPT_PROPS
    ):
        return 'popover-script-position'
    return None


def scan_important_declarations(css: str) -> list[ImportantHit]:
    """Return every `!important` declaration in `css` with its layer, at-rules, and classification."""
    clean = _strip_css_comments(css)
    hits: list[ImportantHit] = []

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
            # Regular style rule
            pos = 0
            for part in body.split(';'):
                chunk = part.strip()
                if ':' in chunk and '!important' in chunk.lower():
                    prop, val = chunk.split(':', 1)
                    prop_name = prop.strip().lower()
                    val_str = val.strip()
                    line_no = clean.count('\n', 0, body_offset + pos) + 1
                    hits.append(
                        ImportantHit(
                            line=line_no,
                            layer=layer,
                            at_rules=at_rules,
                            selector=header,
                            prop=prop_name,
                            value=val_str,
                            category=_classify_important(at_rules, header, prop_name),
                        )
                    )
                pos += len(part) + 1

    walk(clean, 0, None, ())
    return hits


def _layer_bodies(css: str) -> dict[str, str]:
    """Concatenate the bodies of each named top-level `@layer <name> { ... }` block."""
    clean = _strip_css_comments(css)
    bodies: dict[str, list[str]] = {}
    for kind, header, body, _, _ in _iter_css_nodes(clean):
        if kind == 'block' and header.startswith('@layer'):
            name = header[len('@layer'):].strip()
            bodies.setdefault(name, []).append(body)
    return {name: '\n'.join(parts) for name, parts in bodies.items()}


def test_linked_stylesheets_declare_exact_cascade_layer_order_and_have_no_unlayered_rules():
    for path in (APP_CSS_PATH, TEAMS_CSS_PATH, *LAZY_SCREEN_CSS_PATHS):
        css = path.read_text(encoding='utf-8')
        assert EXPECTED_LAYER_STATEMENT in css, f'{path.name} must declare {EXPECTED_LAYER_STATEMENT!r}'
        assert _extract_layer_order(css) == EXPECTED_LAYER_ORDER, (
            f'{path.name} layer order mismatch: {_extract_layer_order(css)}'
        )
        unlayered = find_unlayered_rules(css)
        assert not unlayered, f'{path.name} has unlayered rules that would override @layer blocks:\n' + '\n'.join(unlayered)

    app_layers = _layer_bodies(APP_CSS_PATH.read_text(encoding='utf-8'))
    assert set(app_layers) == set(EXPECTED_LAYER_ORDER), sorted(app_layers)


def test_app_css_only_keeps_platform_required_important_declarations():
    app_css = APP_CSS_PATH.read_text(encoding='utf-8')
    hits = scan_important_declarations(app_css)

    # Confirm the scanner sees every raw !important occurrence in app.css.
    raw_count = len(re.findall(r'!important', _strip_css_comments(app_css), re.I))
    assert len(hits) == raw_count, f'scanner found {len(hits)} !important hits, raw count is {raw_count}'

    disallowed = [h for h in hits if h.category is None]
    assert not disallowed, 'Non-platform !important declarations found in app.css:\n' + '\n'.join(
        f'L{h.line} (layer={h.layer}, at={h.at_rules}): {h.selector} {{ {h.prop}: {h.value} }}'
        for h in disallowed
    )

    counts = Counter(h.category for h in hits)
    assert dict(counts) == EXPECTED_IMPORTANT_COUNTS, (
        f'Platform !important counts changed: got {dict(counts)}, expected {EXPECTED_IMPORTANT_COUNTS}'
    )

    for path in (TEAMS_CSS_PATH, *LAZY_SCREEN_CSS_PATHS):
        extra_hits = scan_important_declarations(path.read_text(encoding='utf-8'))
        assert not extra_hits, f'{path.name} must not use !important: {extra_hits}'


def test_tokens_states_and_utilities_sit_in_their_designated_layers():
    layers = _layer_bodies(APP_CSS_PATH.read_text(encoding='utf-8'))

    # Reset owns box-sizing and the [hidden] platform rule.
    assert '*{box-sizing:border-box}' in layers['reset']
    assert '[hidden]{display:none!important}' in layers['reset']

    # Base owns light, explicit dark, and system dark :root token blocks.
    assert ':root,.export-sheet,.splash-mini.light{' in layers['base']
    assert ':root[data-theme=dark],.splash-mini.dark{' in layers['base']
    assert '@media (prefers-color-scheme:dark){:root:not([data-theme=light]){' in layers['base']

    # States owns interactive/contextual state overrides and disabled tokens.
    for selector in (
        '.person.drop-target{',
        '.dt-check{',
        '.dt-group>td{',
        '.dt-more-row>td{',
        '.wk-wish{',
        ':is(.sd-ctx,.wk-cell.mo-out){',
        '.cause-near{',
        '.cause-ring{',
        '.armed{',
    ):
        assert selector in layers['states'], f'expected {selector!r} in @layer states'

    # Utilities owns high-precedence display/drag/capture overrides, touch targets, and forced colours.
    for selector in (
        '.tab-hidden{display:none}',
        '.slot-covered{display:none}',
        '.fb-measuring .fb-unstick{position:relative;inset:auto}',
        '.tl-dragging,.tl-dragging *{cursor:grabbing;user-select:none}',
        '.export-page *{animation:none;transition:none}',
        ':root{--target:44px}',
        '@media (forced-colors:active){',
    ):
        assert selector in layers['utilities'], f'expected {selector!r} in @layer utilities'


def test_cascade_layer_guard_catches_synthetic_regressions():
    wrong_order = '@layer base, reset, components, screens, states, utilities;\n@layer base { body{margin:0} }'
    assert _extract_layer_order(wrong_order) != EXPECTED_LAYER_ORDER

    unlayered_sample = """
    @layer reset, base, components, screens, states, utilities;
    @layer base { body{margin:0} }
    .stray{padding:4px}
    @media (max-width:720px){ .stray-media{padding:2px} }
    """
    unlayered = find_unlayered_rules(unlayered_sample)
    assert len(unlayered) == 2, unlayered

    important_sample = """
    @layer reset, base, components, screens, states, utilities;
    @layer reset { [hidden]{display:none!important} }
    @layer screens {
      .specificity-fight{padding-left:8px!important}
      .popover.date-pop{left:0!important}
      @media (max-width:720px){
        .popover.date-pop{left:0!important;background:var(--surface)!important}
      }
      @media print { .hide-print{display:none!important} }
      @media (prefers-reduced-motion:reduce) { *{animation:none!important} }
    }
    @layer utilities {
      @media (forced-colors:active) { :focus-visible{outline:2px solid Highlight!important} }
    }
    """
    hits = scan_important_declarations(important_sample)
    allowed = [h for h in hits if h.category is not None]
    disallowed = [h for h in hits if h.category is None]
    assert {h.category for h in allowed} == set(EXPECTED_IMPORTANT_COUNTS)
    assert len(disallowed) == 3, disallowed
    assert {h.prop for h in disallowed} == {'padding-left', 'left', 'background'}
