"""LEAD-QA WCAG pass 2 (v11) fixes, fast and non-browser: the shared form cue rule and server refusal words run in Node
from the compiled client; source guards keep each fix in its one helper (dom.ts)."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from .test_client_menu_keep import SELECTORS
from .test_client_toast_save import FAKE_DOM

SRC = Path(__file__).resolve().parents[1] / 'apps/web/src'
DOM = (SRC / 'dom.ts').read_text(encoding='utf-8')


@pytest.fixture(scope='module')
def run(client_modules):
    node, module = shutil.which('node'), (client_modules / 'dom.js').as_uri()

    def call(expr, *args):
        script = f"const d=await import({json.dumps(module)});const a=JSON.parse(process.argv[1]);console.log(JSON.stringify({expr}));"
        out = subprocess.run([node, '--input-type=module', '-e', script, json.dumps(args)], capture_output=True, text=True, check=True, timeout=30)
        return json.loads(out.stdout)
    return call


@pytest.mark.parametrize('required,optional,cue', [
    (0, 0, None), (0, 5, None),            # nothing required: nothing to mark
    (8, 3, 'optional'), (3, 1, 'optional'),  # most are required: the few optional ones say so
    pytest.param(4, 0, None, id='4-0-required'),  # all required: mark the exception, never stamp (required) on every label
    pytest.param(1, 0, None, id='1-0-required'),
    (2, 2, 'required'), (1, 5, 'required'),  # a tie or most optional: the required ones say so
])
def test_the_fewer_kind_of_field_is_marked(run, required, optional, cue):
    assert run('d.fieldCue(a[0],a[1])', required, optional) == cue


def test_a_schema_refusal_says_the_servers_field_messages(run):
    refusal = {'code': 'SCHEMA_INVALID', 'message': 'Review the highlighted fields',
               'details': [{'field': 'body.payload.maximum_duration_minutes', 'message': 'Input should be greater than or equal to 15'},
                           {'field': 'body.payload.other', 'message': 'Input should be greater than or equal to 15'}]}
    assert run('d.refusalWords(a[0])', refusal) == 'Input should be greater than or equal to 15'
    assert run('d.refusalWords(a[0])', {'code': 'VALUE_INVALID', 'message': 'Name is taken'}) == 'Name is taken'
    assert run('d.refusalWords(a[0])', {**refusal, 'details': []}) == 'Review the highlighted fields'
    # A model check's sentence is said without the validation library's prefix, as api.ts says it (plainWords).
    model = {**refusal, 'details': [{'field': 'body.payload', 'code': 'value_error',
                                     'message': 'Value error, Opening windows must be ordered within one day'}]}
    assert run('d.refusalWords(a[0])', model) == 'Opening windows must be ordered within one day'
    # D-069: a field is named by its title, never its key or path; an unnamed field says the sentence alone.
    timed = {**refusal, 'details': [{'field': 'body.payload.options.search_minutes', 'code': 'greater_than_equal',
                                     'message': 'Input should be greater than or equal to 1'},
                                    {'field': 'body.payload.unknown_key', 'code': 'value_error', 'message': 'Value error, Too many'}]}
    said = run('d.refusalWords(a[0])', timed)
    assert said == 'Search time: Input should be greater than or equal to 1 · Too many', said
    assert 'search_minutes' not in said and 'unknown_key' not in said


def test_forms_mark_fields_only_through_the_shared_helper():
    """maintenance: one marking rule. No asterisk span and no second copy of the label sweep outside dom.ts."""
    bad = [p.name for p in SRC.glob('*.ts') if 'required-mark' in p.read_text(encoding='utf-8')]
    bad += [p.name for p in SRC.glob('*.ts') if p.name != 'dom.ts' and re.search(r":required'\)\)\s*\w+\.append\(", p.read_text(encoding='utf-8'))]
    assert not bad, 'Mark required/optional fields with markFields (dom.ts):\n' + '\n'.join(bad)
    assert 'markFields(form)' in DOM[DOM.index('export function formInto('):DOM.index('function buildSteps(')]


def test_wrong_values_are_marked_on_leaving_and_said_on_save():
    """maintenance: the one error watcher marks a value left wrong on focusout and says Save's first problem politely."""
    watcher = DOM[DOM.index('function watchErrors()'):DOM.index('const problemHost')]
    assert "addEventListener('focusout'" in watcher and 'valueMissing' in watcher and 'showProblem(c)' in watcher
    assert re.search(r'focusProblem\(f\);\s*announce\([^;]*,\s*true\)', watcher)


def test_every_cut_text_class_shows_its_full_text():
    """maintenance (WCAG 1.4.12): the shared tooltip shows what .truncate and .clamp-2 cut; no screen needs its own title."""
    assert re.search(r"CUT_TEXT\s*=\s*'\.truncate,\.clamp-2'", DOM)
    hover = DOM[DOM.index('function hoverContent('):DOM.index('function covered(')]
    assert 'n.matches(CUT_TEXT)' in hover and 'scrollWidth' in hover


def test_no_control_promises_a_dialog_it_does_not_open():
    """maintenance: the waiting proposal's button opens the effect review, so it says so; the decision is the review's own."""
    text = (SRC / 'rule_catalogue.ts').read_text(encoding='utf-8')
    assert 'Approve and activate…' not in text
    assert "button('Review and approve',review," in text


def test_phone_feedback_empty_state_omits_desktop_footer_and_shortcut(client_modules):
    node, module = shutil.which('node'), (client_modules / 'feedback.js').as_uri()
    script = (f"const f=await import({json.dumps(module)});"
              "console.log(JSON.stringify({phone:f.myFeedbackEmptyCopy(true),desktop:f.myFeedbackEmptyCopy(false)}));")
    out = subprocess.run([node, '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=30)
    got = json.loads(out.stdout)
    assert got['phone'] == ''
    assert 'footer' not in got['phone'].lower() and 'Ctrl' not in got['phone'] and 'Shift' not in got['phone']
    assert 'account menu' in got['desktop'] and 'footer' in got['desktop'] and 'Ctrl Shift F' in got['desktop']


def test_phone_my_feedback_page_empty_state_renders_heading_only_with_send_action(client_modules):
    """Compiled client (Node, no browser): on phone width, empty My feedback renders only 'No feedback yet' (zero
    keyboard-shortcut or footer guidance) while keeping the Send feedback button available and without a shortcut tip."""
    node, feedback_url = shutil.which('node'), (client_modules / 'feedback.js').as_uri()
    script = FAKE_DOM + SELECTORS + f"""
globalThis.window = globalThis;
globalThis.Element = N;
const winEvents = new EventTarget();
window.addEventListener = winEvents.addEventListener.bind(winEvents);
window.removeEventListener = winEvents.removeEventListener.bind(winEvents);
window.dispatchEvent = winEvents.dispatchEvent.bind(winEvents);
for (const k of ['HTMLInputElement', 'HTMLSelectElement', 'HTMLTextAreaElement', 'HTMLFormElement', 'HTMLFieldSetElement']) {{
  globalThis[k] ??= class {{ checkValidity() {{ return true; }} }};
}}
const store = new Map();
globalThis.localStorage = {{
  getItem: k => store.has(k) ? store.get(k) : null,
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: k => store.delete(k),
  clear: () => store.clear(),
}};
globalThis.CSS = {{ escape: s => String(s).replace(/([^a-zA-Z0-9_-])/g, '\\\\$1') }};
globalThis.scrollX = 0;
globalThis.scrollY = 0;
globalThis.IntersectionObserver = class {{ observe() {{}} unobserve() {{}} disconnect() {{}} }};
globalThis.ResizeObserver = class {{ observe() {{}} unobserve() {{}} disconnect() {{}} }};
N.prototype.scrollIntoView = function() {{}};
N.prototype.scrollTop = 0;
N.prototype.offsetHeight = 40;
N.prototype.clientHeight = 700;
N.prototype.clientWidth = 390;
N.prototype.offsetWidth = 390;
globalThis.getComputedStyle = () => ({{ overflowX: 'visible', getPropertyValue: () => '' }});
Object.defineProperty(N.prototype, 'placeholder', {{
  get() {{ return this.getAttribute('placeholder') || ''; }},
  set(v) {{ this.setAttribute('placeholder', String(v)); }},
}});
Object.defineProperty(N.prototype, 'value', {{
  get() {{ return this._val ?? this.getAttribute('value') ?? ''; }},
  set(v) {{ this._val = String(v); }},
}});
let phoneMode = true;
globalThis.matchMedia = (q) => ({{
  get matches() {{ return /max-width:\\s*720px/.test(q) ? phoneMode : false; }},
  addEventListener() {{}},
  removeEventListener() {{}},
}});
globalThis.fetch = async (url) => {{
  const path = String(url);
  if (path.startsWith('/api/feedback')) {{
    return new Response(JSON.stringify({{ rows: [], total: 0, page: 1, page_size: 50 }}), {{
      status: 200, headers: {{ 'Content-Type': 'application/json' }},
    }});
  }}
  if (path.startsWith('/api/table-views')) {{
    return new Response(JSON.stringify({{ views: [] }}), {{
      status: 200, headers: {{ 'Content-Type': 'application/json' }},
    }});
  }}
  return new Response(JSON.stringify({{}}), {{ status: 200, headers: {{ 'Content-Type': 'application/json' }} }});
}};

const fb = await import({json.dumps(feedback_url)});
fb.installFeedback({{
  me: () => ({{ identity_id: 'id-staff', roles: ['staff'], deployment: 'dev' }}),
  navigate: () => {{}},
  zone: () => 'UTC',
  pageLabel: (r) => r || 'My feedback',
}});

async function mountView(isPhone) {{
  phoneMode = isPhone;
  globalThis.innerWidth = isPhone ? 390 : 1440;
  globalThis.innerHeight = isPhone ? 844 : 900;
  const host = document.createElement('div');
  body.replaceChildren(host);
  await fb.feedbackPage(host, {{ mine: true, query: new URLSearchParams(), triage: false, github: false }});
  await new Promise(r => setTimeout(r, 0));
  const emptyNode = host.querySelector('.empty-state');
  const heading = emptyNode?.all().find(n => n.tagName === 'H2')?.textContent?.trim() || '';
  const paragraphs = (emptyNode?.all() || []).filter(n => n.tagName === 'P').map(n => n.textContent.trim());
  const sendBtn = host.querySelectorAll('button').find(b => b.textContent.trim() === 'Send feedback');
  return {{
    heading,
    paragraphs,
    emptyText: emptyNode?.textContent?.trim() || '',
    hasSendButton: !!sendBtn,
    sendButtonDisabled: !!sendBtn?.disabled,
    sendButtonTip: sendBtn?.getAttribute('data-tip') ?? null,
  }};
}}

const result = {{
  phone: await mountView(true),
  desktop: await mountView(false),
}};
console.log(JSON.stringify(result));
process.exit(0);
"""
    proc = subprocess.run([node, '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    got = json.loads(proc.stdout)

    phone = got['phone']
    assert phone['heading'] == 'No feedback yet'
    assert phone['paragraphs'] == []
    assert phone['emptyText'] == 'No feedback yet'
    for forbidden in ('Ctrl', 'Shift', 'F', 'footer', 'account menu'):
        assert forbidden not in phone['emptyText'], (forbidden, phone)
    assert phone['hasSendButton'] is True
    assert phone['sendButtonDisabled'] is False
    assert phone['sendButtonTip'] is None

    desktop = got['desktop']
    assert desktop['heading'] == 'No feedback yet'
    assert len(desktop['paragraphs']) == 1
    assert 'account menu' in desktop['paragraphs'][0]
    assert 'footer' in desktop['paragraphs'][0]
    assert 'Ctrl Shift F' in desktop['paragraphs'][0]
    assert desktop['hasSendButton'] is True
    assert desktop['sendButtonTip'] == 'Ctrl Shift F'
