"""Touch targets for unlabelled selection checkboxes and the phone select-all menu caret."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DESIGN = ROOT / 'DESIGN.md'
CSS = ROOT / 'apps/web/public/assets/app.css'
DOM_TS = ROOT / 'apps/web/src/dom.ts'
BULK_TS = ROOT / 'apps/web/src/bulk.ts'


def _strip_comments(css: str) -> str:
    return re.sub(r'/\*.*?\*/', '', css, flags=re.S)


def _phone_touch_block(css: str) -> str:
    marker = '@media(max-width:720px){\n  :root{--target:44px}'
    assert marker in css, 'missing phone touch targets block in app.css'
    block = css[css.index(marker):]
    return block[:block.index('\n}\n')]


def test_design_doc_describes_native_label_wrapper_and_phone_caret():
    """DESIGN.md § Touch targets reflects checkTarget's native <label> wrapper and the 44 px phone caret target."""
    text = DESIGN.read_text(encoding='utf-8')
    match = re.search(r'^- Touch targets \(.*?(?=^\- |\Z)', text, flags=re.M | re.S)
    assert match, 'missing Touch targets bullet in DESIGN.md'
    bullet = match.group(0)

    # Unlabelled selection checkboxes wrap the native <input> in a native <label>, not a pseudo-element.
    checkbox_sentence = re.search(r'A checkbox or radio.+?\.(?=\s|$)', bullet, flags=re.S)
    assert checkbox_sentence, 'missing checkbox/radio sentence in Touch targets bullet'
    sentence = checkbox_sentence.group(0)
    assert '::after' not in sentence, f'stale pseudo-element claim for checkboxes: {sentence}'
    assert '<label>' in sentence and 'checkTarget' in sentence, sentence
    assert '.dt-check-hit' in sentence, sentence
    assert '.dt-check-menu' in sentence and '44' in sentence, sentence


def test_selection_head_uses_check_target_label_beside_caret_button():
    """dom.ts wraps unlabelled checkboxes in <label class="dt-check-hit"> and bulk.ts pairs it with .dt-check-menu."""
    dom = DOM_TS.read_text(encoding='utf-8')
    bulk = BULK_TS.read_text(encoding='utf-8')
    assert "export const checkTarget=(input:HTMLInputElement)=>el('label',{class:'dt-check-hit'},input);" in dom
    assert "class:'dt-check-menu'" in bulk
    assert "el('span',{class:'dt-check-head'},checkTarget(all),caret)" in bulk


def test_phone_select_all_caret_has_44px_non_overlapping_target_and_compact_desktop():
    """Desktop keeps its 56 px column. Phone gives both 44 px targets a gap within the sticky column."""
    raw_css = CSS.read_text(encoding='utf-8')
    css = _strip_comments(raw_css)

    # Desktop base rules remain compact and centred.
    assert re.search(
        r'\.dt-check-head\{display:inline-flex;align-items:center;gap:0\}',
        css,
    )
    menu_rule = re.search(r'\.dt-check-menu\{([^}]+)\}', css)
    assert menu_rule, 'missing base .dt-check-menu rule'
    menu_body = menu_rule.group(1)
    for decl in ('display:inline-grid', 'place-items:center', 'width:24px', 'height:24px', 'flex:none'):
        assert decl in menu_body, f'base .dt-check-menu missing {decl!r}: {menu_body}'
    assert '.dt-check-menu .icon{width:12px;height:12px}' in css
    assert '.dt-table:has(.dt-check-head){--dt-check-w:56px}' in css

    # Focus ring draws inside the header box so .table-scroll never clips it.
    assert re.search(r':is\([^)]*\bth \.dt-check-menu\b[^)]*\):focus-visible\{outline-offset:-2px\}', css)

    # The sticky offset includes the gap between select-all and its menu.
    phone = _strip_comments(_phone_touch_block(raw_css))
    shared_rule = re.search(r':root :is\((.+?)\):not\(\.app-footer \*\)\{([^}]+)\}', phone, flags=re.S)
    assert shared_rule, 'missing shared phone target-size rule'
    selectors = [part.strip() for part in shared_rule.group(1).split(',')]
    assert '.dt-check-menu' in selectors, 'phone touch block must cover .dt-check-menu'
    assert 'min-width:var(--target)' in shared_rule.group(2)
    assert 'min-height:var(--target)' in shared_rule.group(2)

    assert ':root .dt-check-hit{display:inline-grid;width:var(--target);height:var(--target);place-items:center;vertical-align:middle;cursor:pointer}' in phone
    assert ':root .dt-check-head{gap:var(--space-3)}' in phone
    assert ':root .dt-table:has(.dt-check-head){--dt-check-w:calc(var(--target) * 2 + var(--space-3))}' in phone
    assert ':root .dt-table:has(.dt-check-hit):not(:has(.dt-check-head)){--dt-check-w:var(--target)}' in phone
    assert ':root .dt-table .dt-check:has(.dt-check-hit){padding:0;text-align:left}' in phone
