"""Client unit tests for inline contextual help icons in Department settings and shared form helpers:
1. In Department settings General, both "Working days for prorated targets" and "Leave on planning issues"
   (and every sibling help-icon field across all Department settings tabs) place their help button inline
   inside .field-head beside the label text — never as a standalone sibling between the label and control —
   and wire aria-describedby to the screen-reader explanation.
2. "Allow searches across departments" uses check()'s hint inside .check-text with clean aria-label and
   aria-describedby rather than dropping a help button on a checkbox label.
3. attachHelp() pairs labels into .field-head and legends into .help-tail, and markFields() still marks
   optional/required cues on fields using .field-head while keeping label and help button adjacent.
4. Duty types form controls ("Session ends", "Colour", "If nobody volunteers") use attachHelp() rather
   than naked label.after(...) or legend.append(...), and app.css keeps .field-head horizontal inline.
"""
import json
import pathlib
import re
import subprocess

from tests.test_client_department_general_save import DEPT_DOM, _run_department_page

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


def test_department_settings_general_and_sibling_tabs_render_inline_help_icons(client_modules):
    out = _run_department_page(client_modules, r"""
const inspectField = labelText => {
  const label = target.querySelectorAll('label').find(l => l.textContent.trim() === labelText);
  if (!label) throw new Error('missing label: ' + labelText);
  const head = label.parentElement;
  const fieldWrap = label.closest('.field');
  const headKids = head ? head.children : [];
  const fieldKids = fieldWrap ? fieldWrap.children : [];
  const btn = headKids.find(k => k.tagName === 'BUTTON' && k.hasAttribute('data-help'));
  const control = fieldKids.find(k => k.tagName === 'SELECT' || k.tagName === 'INPUT' || k.tagName === 'TEXTAREA');
  const descIds = (control?.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean);
  const descText = descIds.map(id => fieldWrap?.querySelector('#' + id)?.textContent || '').join(' ').trim();
  return {
    headClass: head?.className || '',
    headChildTags: headKids.map(k => k.tagName),
    fieldDirectChildTags: fieldKids.map(k => k.tagName),
    fieldDirectHelpButtons: fieldKids.filter(k => k.tagName === 'BUTTON' && k.hasAttribute('data-help')).length,
    buttonImmediatelyAfterLabel: !!btn && headKids.indexOf(btn) === headKids.indexOf(label) + 1,
    buttonAriaLabel: btn?.getAttribute('aria-label') || '',
    buttonTip: btn?.getAttribute('data-tip') || '',
    headBeforeControl: !!head && !!control && fieldKids.indexOf(head) < fieldKids.indexOf(control),
    hasDescribedBy: descIds.length > 0 && descText.length > 0,
  };
};

out.workCalendar = inspectField('Working days for prorated targets');
out.leave = inspectField('Leave on planning issues');
out.printMinScale = inspectField('Minimum print scale (%)');

// Open every remaining lazy-mounted tab so all sibling Department settings panels are audited.
const tabButtons = target.querySelectorAll('button').filter(b => b.getAttribute('role') === 'tab');
out.tabNames = tabButtons.map(b => b.textContent.trim());
const seenHelpLabels = new Set();
out.nakedFieldHelpButtons = [];
out.badLegendHelpButtons = [];

const auditVisibleHelpButtons = () => {
  for (const btn of target.querySelectorAll('button').filter(b => b.hasAttribute('data-help'))) {
    seenHelpLabels.add(btn.getAttribute('aria-label') || '');
    const parent = btn.parentElement;
    if (!parent) {
      out.nakedFieldHelpButtons.push(btn.getAttribute('aria-label') || '');
      continue;
    }
    if (parent.matches('.field') || parent.matches('.pick-field')) {
      out.nakedFieldHelpButtons.push(btn.getAttribute('aria-label') || '');
    }
    if (parent.tagName === 'LEGEND') {
      out.badLegendHelpButtons.push(btn.getAttribute('aria-label') || '');
    }
    if (parent.matches('.field-head')) {
      const kids = parent.children;
      const idx = kids.indexOf(btn);
      const prev = idx > 0 ? kids[idx - 1] : null;
      if (!prev || !(prev.tagName === 'LABEL' || prev.classList.contains('field-label') || prev.classList.contains('pick-label'))) {
        out.nakedFieldHelpButtons.push('bad-head:' + (btn.getAttribute('aria-label') || ''));
      }
    } else if (parent.matches('.help-tail')) {
      if (parent.parentElement?.tagName !== 'LEGEND') {
        out.badLegendHelpButtons.push('bad-tail:' + (btn.getAttribute('aria-label') || ''));
      }
    } else {
      out.nakedFieldHelpButtons.push('unexpected-parent:' + parent.tagName + ':' + parent.className);
    }
  }
};

auditVisibleHelpButtons();
for (const tabBtn of tabButtons) {
  tabBtn.click();
  auditVisibleHelpButtons();
}
// Return to General tab and verify Allow searches across departments checkbox switch uses check()'s hint cleanly.
tabButtons[0].click();
out.totalHelpButtons = seenHelpLabels.size;

const shareInput = target.querySelectorAll('input').find(i => i.getAttribute('name') === 'Allow searches across departments');
const shareWrap = shareInput?.closest('label');
const shareDescId = shareInput?.getAttribute('aria-describedby') || '';
const shareHint = shareDescId ? shareWrap?.querySelector('#' + shareDescId) : null;
out.sharePeople = {
  found: !!shareInput && !!shareWrap,
  ariaLabel: shareInput?.getAttribute('aria-label') || '',
  hasVisibleHint: !!shareHint && shareHint.classList.contains('hint'),
  hasSrOnlyChild: !!shareWrap?.querySelector('.sr-only'),
};
""")

    for key, expected_btn_label in (
        ('workCalendar', 'How prorating works'),
        ('leave', 'About Leave on planning issues'),
        ('printMinScale', 'About Minimum print scale (%)'),
    ):
        info = out[key]
        assert info['headClass'] == 'field-head', (key, info)
        assert info['headChildTags'] == ['LABEL', 'BUTTON'], (key, info)
        assert info['fieldDirectHelpButtons'] == 0, (key, info)
        assert info['buttonImmediatelyAfterLabel'] is True, (key, info)
        assert info['buttonAriaLabel'] == expected_btn_label, (key, info)
        assert info['buttonTip'], (key, info)
        assert info['headBeforeControl'] is True, (key, info)
        assert info['hasDescribedBy'] is True, (key, info)

    assert len(out['tabNames']) == 5
    assert out['totalHelpButtons'] >= 10
    assert out['nakedFieldHelpButtons'] == []
    assert out['badLegendHelpButtons'] == []
    assert out['sharePeople'] == {
        'found': True,
        'ariaLabel': 'Allow searches across departments',
        'hasVisibleHint': True,
        'hasSrOnlyChild': False,
    }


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
