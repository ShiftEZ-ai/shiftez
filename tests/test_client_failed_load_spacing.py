"""Unit tests for shared failed-load notice structure and tokenized action spacing."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_CSS_PATH = ROOT / 'apps/web/public/assets/app.css'


def _strip_css_comments(css: str) -> str:
    return re.sub(r'/\*[\s\S]*?\*/', '', css)


def _extract_layer_body(css: str, layer_name: str) -> str:
    clean = _strip_css_comments(css)
    marker = f'@layer {layer_name}'
    start = clean.index(marker)
    brace = clean.index('{', start)
    depth, pos = 1, brace + 1
    while pos < len(clean) and depth > 0:
        depth += {'{': 1, '}': -1}.get(clean[pos], 0)
        pos += 1
    assert depth == 0, f'unbalanced braces in @layer {layer_name}'
    return clean[brace + 1:pos - 1]


def _parse_rules(block: str) -> list[tuple[str, dict[str, str]]]:
    rules: list[tuple[str, dict[str, str]]] = []
    i, n = 0, len(block)
    while i < n:
        while i < n and block[i] in ' \t\r\n;':
            i += 1
        if i >= n:
            break
        brace = block.find('{', i)
        if brace == -1:
            break
        selector = ' '.join(block[i:brace].split())
        depth, j = 1, brace + 1
        while j < n and depth > 0:
            depth += {'{': 1, '}': -1}.get(block[j], 0)
            j += 1
        body = block[brace + 1:j - 1]
        if not selector.startswith('@') and '{' not in body:
            decls: dict[str, str] = {}
            for part in body.split(';'):
                chunk = part.strip()
                if ':' in chunk:
                    prop, val = chunk.split(':', 1)
                    decls[prop.strip().lower()] = ' '.join(val.strip().split())
            rules.append((selector, decls))
        i = j
    return rules


def _root_space_tokens(css: str) -> dict[str, int]:
    base = _extract_layer_body(css, 'base')
    return {
        name: int(px)
        for name, px in re.findall(r'(--space-[\w-]+)\s*:\s*(\d+)px\b', base)
    }


def _run_node(script: str) -> dict:
    done = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert done.returncode == 0, f'stdout:\n{done.stdout}\nstderr:\n{done.stderr}'
    return json.loads(done.stdout)


def test_failed_load_notice_renders_retry_and_report_actions_in_shared_container(client_modules):
    api_url = (client_modules / 'api.js').as_uri()
    dom_url = (client_modules / 'dom.js').as_uri()
    script = f"""
const API_URL = {json.dumps(api_url)};
const DOM_URL = {json.dumps(dom_url)};

class FakeNode {{
  constructor(tag) {{
    this.tagName = tag.toUpperCase();
    this.attrs = new Map();
    this.children = [];
    this.listeners = new Map();
    this.parentElement = null;
    this.isConnected = true;
    this.classList = {{
      _set: new Set(),
      add: (...xs) => xs.forEach(x => this.classList._set.add(x)),
      remove: (...xs) => xs.forEach(x => this.classList._set.delete(x)),
      contains: x => this.classList._set.has(x),
      toggle: (x, on) => (on ? this.classList._set.add(x) : this.classList._set.delete(x)),
    }};
  }}
  set className(v) {{ this.classList._set = new Set(String(v || '').split(/\\s+/).filter(Boolean)); }}
  get className() {{ return [...this.classList._set].join(' '); }}
  setAttribute(k, v) {{ this.attrs.set(k, String(v)); }}
  getAttribute(k) {{ return this.attrs.get(k) ?? null; }}
  hasAttribute(k) {{ return this.attrs.has(k); }}
  addEventListener(k, fn) {{ this.listeners.set(k, [...(this.listeners.get(k) || []), fn]); }}
  click() {{ for (const fn of this.listeners.get('click') || []) fn({{ target: this, currentTarget: this }}); }}
  append(...nodes) {{
    for (const n of nodes) {{
      if (n && typeof n === 'object') n.parentElement = this;
      this.children.push(n);
    }}
  }}
  get firstChild() {{ return this.children[0] ?? null; }}
  after(...nodes) {{
    if (!this.parentElement) return;
    const i = this.parentElement.children.indexOf(this);
    for (const n of nodes) if (n && typeof n === 'object') n.parentElement = this.parentElement;
    this.parentElement.children.splice(i + 1, 0, ...nodes);
  }}
  get textContent() {{
    return this.children.map(c => typeof c === 'string' ? c : (c && typeof c === 'object' ? c.textContent : '')).join('');
  }}
  set textContent(v) {{
    this.children = v === '' || v == null ? [] : [String(v)];
  }}
  querySelectorAll() {{ return []; }}
}}
class FakeText {{
  constructor(t) {{ this.textContent = String(t); this.parentElement = null; }}
  after(...nodes) {{
    if (!this.parentElement) return;
    const i = this.parentElement.children.indexOf(this);
    for (const n of nodes) if (n && typeof n === 'object') n.parentElement = this.parentElement;
    this.parentElement.children.splice(i + 1, 0, ...nodes);
  }}
}}

globalThis.Node = FakeNode;
globalThis.HTMLElement = FakeNode;
globalThis.Element = FakeNode;
globalThis.MutationObserver = class {{ observe() {{}} disconnect() {{}} }};
globalThis.document = {{
  body: new FakeNode('body'),
  createElement: tag => new FakeNode(tag),
  createElementNS: (_ns, tag) => new FakeNode(tag),
  createTextNode: text => new FakeText(text),
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
}};
globalThis.location = {{ hash: '#rules' }};
globalThis.window = {{ addEventListener() {{}}, dispatchEvent() {{}}, setTimeout, clearTimeout }};

const api = await import(API_URL);
const dom = await import(DOM_URL);

const reported = [];
let retries = 0;
dom.setProblemReporter({{
  available: () => true,
  report: message => reported.push(message),
}});

const describe = node => ({{
  classes: [...node.classList._set],
  role: node.getAttribute('role'),
  elements: node.children
    .filter(c => c instanceof FakeNode)
    .map(c => ({{
      tag: c.tagName,
      classes: [...c.classList._set],
      text: c.textContent,
      ariaLabel: c.getAttribute('aria-label'),
    }})),
}});

const serverErr = new api.ApiError('SERVER_ERROR', 'The service had a problem.', 503);
const both = dom.readFailed('Rules', serverErr, () => {{ retries++; }}, 'Rules');
for (const child of both.children) {{
  if (child instanceof FakeNode && child.tagName === 'BUTTON') child.click();
}}

const timeoutErr = new api.ApiError('READ_TIMEOUT', 'Didn’t load in 1:00.', 0);
const retryOnlyTimeout = dom.readFailed('Inbox', timeoutErr, () => {{ retries++; }}, 'Inbox');

dom.setProblemReporter({{ available: () => false, report: () => {{}} }});
const retryOnlyNoReporter = dom.readFailed('Configuration', serverErr, () => {{ retries++; }});

dom.setProblemReporter({{ available: () => true, report: message => reported.push(message) }});
const unavailable = dom.unavailableNote('System', serverErr, {{
  retry: () => {{ retries++; }},
  what: 'System',
  compact: true,
}});

console.log(JSON.stringify({{
  both: describe(both),
  retryOnlyTimeout: describe(retryOnlyTimeout),
  retryOnlyNoReporter: describe(retryOnlyNoReporter),
  unavailable: describe(unavailable),
  retries,
  reported,
}}));
process.exit(0);
"""
    out = _run_node(script)

    both = out['both']
    assert {'notice', 'error', 'read-failed'} <= set(both['classes'])
    assert both['role'] == 'alert'
    assert [(e['tag'], e['text']) for e in both['elements']] == [
        ('SPAN', 'Couldn’t load Rules. The service had a problem.'),
        ('BUTTON', 'Retry'),
        ('BUTTON', 'Report this problem'),
    ]
    assert {'button', 'secondary', 'small'} <= set(both['elements'][1]['classes'])
    assert both['elements'][1]['ariaLabel'] == 'Retry loading Rules'
    assert {'link-button', 'notice-report'} <= set(both['elements'][2]['classes'])
    assert out['retries'] == 1
    assert out['reported'] == ['Couldn’t load Rules. The service had a problem.']

    timeout_case = out['retryOnlyTimeout']
    assert {'notice', 'warning', 'read-failed'} <= set(timeout_case['classes'])
    assert [(e['tag'], e['text']) for e in timeout_case['elements']] == [('BUTTON', 'Retry')]

    no_reporter = out['retryOnlyNoReporter']
    assert {'notice', 'error', 'read-failed'} <= set(no_reporter['classes'])
    assert [(e['tag'], e['text']) for e in no_reporter['elements']] == [
        ('SPAN', 'Couldn’t load Configuration. The service had a problem.'),
        ('BUTTON', 'Retry'),
    ]

    unavailable = out['unavailable']
    assert {'notice', 'error', 'read-failed', 'read-unavailable', 'is-compact'} <= set(unavailable['classes'])
    assert [(e['tag'], e['text']) for e in unavailable['elements']] == [
        ('SPAN', 'Couldn’t load System. The service had a problem.'),
        ('BUTTON', 'Retry'),
        ('BUTTON', 'Report this problem'),
    ]


def test_app_css_gives_failed_load_notices_tokenized_flex_gap_and_wrapping():
    css = APP_CSS_PATH.read_text(encoding='utf-8')
    space_tokens = _root_space_tokens(css)
    components_rules = _parse_rules(_extract_layer_body(css, 'components'))

    failed_rule = next(
        (
            (sel, decls)
            for sel, decls in components_rules
            if '.read-failed' in sel and '.read-unavailable' in sel and '.home-offline' in sel and 'display' in decls
        ),
        None,
    )
    assert failed_rule is not None, 'expected shared @layer components flex-gap rule for failed-load notices'
    selector, decls = failed_rule
    assert '.notice:has(>.button,>.notice-report)' in selector
    assert decls.get('display') == 'flex'
    assert decls.get('flex-wrap') == 'wrap'
    assert decls.get('align-items') == 'center'

    gap_val = decls.get('gap', '')
    assert 'px' not in gap_val, f'failed-load notice gap must use --space-* tokens, not raw px: {gap_val!r}'
    gap_tokens = re.findall(r'var\((--space-[\w-]+)\)', gap_val)
    assert gap_tokens, f'expected tokenized gap on failed-load notice, got {gap_val!r}'
    for token in gap_tokens:
        assert token in space_tokens, f'unknown spacing token {token}'
        assert space_tokens[token] > 0, f'failed-load notice gap token {token} must be > 0px'

    span_rule = next(
        (
            decls
            for sel, decls in components_rules
            if '.read-failed' in sel and '>span' in sel
        ),
        None,
    )
    assert span_rule is not None and span_rule.get('min-width') == '0'

    action_rule = next(
        (
            decls
            for sel, decls in components_rules
            if '.notice>' in sel and '.button' in sel and '.notice-report' in sel
        ),
        None,
    )
    assert action_rule is not None
    assert action_rule.get('flex') == 'none'
    assert action_rule.get('max-width') == '100%'

    compact_rule = next(
        (
            decls
            for sel, decls in components_rules
            if sel == '.notice.read-unavailable.is-compact'
        ),
        None,
    )
    assert compact_rule is not None
    compact_gap = compact_rule.get('gap', '')
    assert 'px' not in compact_gap
    compact_tokens = re.findall(r'var\((--space-[\w-]+)\)', compact_gap)
    assert compact_tokens and all(space_tokens[t] > 0 for t in compact_tokens)
