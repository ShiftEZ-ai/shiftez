"""Client unit tests for inline contextual help icons in shared form helpers:
1. attachHelp() pairs labels into .field-head and legends into .help-tail, and markFields() still marks
   optional/required cues on fields using .field-head while keeping label and help button adjacent.
2. Duty types form controls ("Session ends", "Colour", "If nobody volunteers") use attachHelp() rather
   than naked label.after(...) or legend.append(...), and app.css keeps .field-head horizontal inline.
"""
import json
import pathlib
import re
import subprocess

from tests.test_client_settings_sections import DEPT_DOM

ROOT = pathlib.Path(__file__).resolve().parents[1]
WEB_SRC = ROOT / 'apps/web/src'
APP_CSS = ROOT / 'apps/web/public/assets/app.css'

MARK_DOM = DEPT_DOM + r"""
Object.defineProperty(N.prototype, 'required', {
  get() { return 'required' in this.attrs && this.attrs.required !== 'false'; },
  set(v) { if (v) this.attrs.required = ''; else delete this.attrs.required; },
  configurable: true,
});
Object.defineProperty(N.prototype, 'nextElementSibling', {
  get() {
    const p = this.parentElement;
    if (!p) return null;
    const kids = p.children;
    const idx = kids.indexOf(this);
    return idx >= 0 && idx + 1 < kids.length ? kids[idx + 1] : null;
  },
  configurable: true,
});
N.prototype.matches = function (s) {
  return s.split(',').some(part => {
    const last = part.trim().replace(/^:scope>/, '').split(/[\s>]+/).at(-1);
    if (/:hover|:modal/.test(last)) return false;
    const tag = (last.match(/^[a-z]+/i) || [])[0];
    const bare = last.replace(/:not\([^)]*\)/g, '');
    const nots = [...last.matchAll(/:not\(([^)]*)\)/g)].map(x => x[1]);
    const attrOk = (m, n) => {
      const [, name, op, val] = m;
      const cur = n.getAttribute(name);
      if (!op) return name === 'hidden' ? n.hidden : n.hasAttribute(name);
      const want = val.replace(/^["']|["']$/g, '');
      if (op === '=') return cur === want;
      if (op === '~=') return (cur || '').split(/\s+/).includes(want);
      return false;
    };
    const ok = (sel, n) =>
      [...sel.matchAll(/\.([\w-]+)/g)].every(x => n.classList.contains(x[1])) &&
      [...sel.matchAll(/#([\w-]+)/g)].every(x => n.id === x[1]) &&
      [...sel.matchAll(/\[([\w-]+)(?:(=|~=)([^\]]+))?\]/g)].every(m => attrOk(m, n));
    return (
      this.tagName !== '#TEXT' &&
      (!tag || this.tagName === tag.toUpperCase()) &&
      ok(bare, this) &&
      !nots.some(x => x && ok(x, this))
    );
  });
};
"""


def test_attach_help_and_mark_fields_keep_inline_head_and_optional_cues(client_modules):
    dom_url = json.dumps((client_modules / 'dom.js').as_uri())
    script = MARK_DOM + f"""
const DOM_URL = {dom_url};
const {{el, field, select, helpButton, attachHelp, markFields}} = await import(DOM_URL);

const form = el('form', {{class: 'form-grid'}});
const req1 = field('Name', 'text', '', {{required: true}});
const req2 = select('Purpose', [{{value: 'staffed', label: 'Staffed'}}], 'staffed', true);
const optEnd = field('Session ends', 'text', '');
attachHelp(optEnd.wrap.querySelector('label'), helpButton('About Session ends', 'Set hours explanation.', 'field-help'));
const legendWrap = el('fieldset', {{class: 'multi-field'}}, el('legend', {{}}, 'Colour'), el('div', {{}}));
attachHelp(legendWrap.querySelector('legend'), helpButton('About Colour', 'Swatch explanation.', 'field-help'));
form.append(req1.wrap, req2.wrap, optEnd.wrap, legendWrap);
document.body.append(form);

markFields(form);
// Re-running markFields must replace cues cleanly without duplicating sr-only spans.
markFields(form);

const endHead = optEnd.wrap.querySelector('.field-head');
const endHeadKids = endHead.children;
const endLabel = optEnd.wrap.querySelector('label');
const endCues = optEnd.wrap.querySelectorAll('.sr-only').filter(s => s.id.startsWith('field-cue-'));
const legend = legendWrap.querySelector('legend');
const tail = legend.querySelector('.help-tail');
const tailBtn = tail?.querySelector('button');

console.log(JSON.stringify({{
  endHeadChildTags: endHeadKids.map(k => k.tagName),
  endDirectHelpButtons: optEnd.wrap.children.filter(k => k.tagName === 'BUTTON').length,
  endCueAttr: endLabel.getAttribute('data-cue'),
  endCueCount: endCues.length,
  endCueAfterHead: endHead.nextElementSibling === endCues[0],
  endDescribedByHasCue: (optEnd.input.getAttribute('aria-describedby') || '').includes(endCues[0]?.id || 'missing'),
  legendHasTail: !!tail,
  tailHasHelpButton: !!tailBtn && tailBtn.hasAttribute('data-help'),
  fieldsetAriaLabel: legendWrap.getAttribute('aria-label'),
}}));
process.exit(0);
"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    out = json.loads(run.stdout.strip().splitlines()[-1])
    assert out == {
        'endHeadChildTags': ['LABEL', 'BUTTON'],
        'endDirectHelpButtons': 0,
        'endCueAttr': 'optional',
        'endCueCount': 1,
        'endCueAfterHead': True,
        'endDescribedByHasCue': True,
        'legendHasTail': True,
        'tailHasHelpButton': True,
        'fieldsetAriaLabel': 'Colour',
    }


def test_forms_and_css_keep_field_help_buttons_inline():
    forms_src = (WEB_SRC / 'forms.ts').read_text(encoding='utf-8')
    assert "attachHelp(defaultEnd.wrap.querySelector('label'),helpButton('About Session ends'" in forms_src
    assert "attachHelp(colour.wrap.querySelector('legend'),helpButton('About Colour'" in forms_src
    assert "attachHelp(unfilled.wrap.querySelector('label'),helpButton('About If nobody volunteers'" in forms_src

    for ts_file in sorted(WEB_SRC.glob('*.ts')):
        src = ts_file.read_text(encoding='utf-8')
        assert not re.search(r"querySelector\('label'\)\?\.after\([^)]*helpButton", src), ts_file.name
        assert not re.search(r"querySelector\('legend'\)\?\.append\([^)]*helpButton", src), ts_file.name

    css = APP_CSS.read_text(encoding='utf-8')
    assert re.search(r'\.field\{display:flex;flex-direction:column;gap:var\(--space-1-5\);min-width:0\}', css)
    field_head_match = re.search(r'\.field-head\{([^}]*)\}', css)
    assert field_head_match, 'missing .field-head rule in app.css'
    field_head_body = field_head_match.group(1)
    assert 'display:flex' in field_head_body
    assert 'align-items:center' in field_head_body
    assert 'gap:var(--space-1)' in field_head_body
    assert 'flex-direction:column' not in field_head_body
    assert 'flex-wrap:wrap' not in field_head_body
    assert '.field-head>.icon-button[data-help],.form-section-head>.field-help{width:24px;height:24px;flex:none}' in css
    assert '.field-head>.icon-button[data-help]{margin-block:calc(-1 * var(--space-1))}' in css
    assert '.help-tail{display:inline-flex;align-items:center;gap:var(--space-1);white-space:nowrap}' in css
    assert '.help-tail>.icon-button[data-help]{width:24px;height:24px;margin-left:0;flex:none}' in css
