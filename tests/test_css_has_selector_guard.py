"""Regression guard for Issue #5107: replaced broad `:has()` descendants and high-ancestor `:has()` rules never return.

Verifies two invariants across all stylesheets under `apps/web/public/assets/*.css`:
1. None of the replaced broad `:has()` trailing-descendant or high-ancestor patterns exist anywhere in CSS.
2. Every remaining `:has()`-before-subject selector is explicitly accounted for in an allowlist so new broad `:has()`
   descendant selectors cannot silently slip into stylesheets.
3. The explicit class-sync helpers that replaced `:has()` (contained layout, section-head button counts, crowded tabs,
   selection bars, and sheet group dividers) toggle their classes deterministically.
"""
import json
import subprocess

from .test_web_has_selectors import SHEETS, compounds, selectors


FORBIDDEN_PATTERNS = (
    # Issue #5107 top measured culprits (body + comment)
    'div:has(>.rt)',
    'div:has(>div>.rt)',
    '.page-contained>div:has(',
    '.page-contained>div>div:has(',
    '.page-contained:not(:has(',
    '#main.page-contained:not(:has(',
    '.planner-bar:not(:has(.rota-switcher))',
    'body:has(#schedule-view .empty-state .button.primary)',
    '.shell:has(>.dock-panel) ',
    '.shell:has(>.dock-panel)>',
    '.shell:has(>.dock-panel .rc-decide-foot)',
    '.shell:not(:has(>.dock-panel))',
    '.planner-body:has(>.rk-panel)',
    '.planner-body:has(.side-panel',
    '.section-head .actions:has(',
    '.dt-toolbar:has(>.request-wishes',
    '.sd-bar:has(>.team-box)',
    '.person-panel .page-tabs:has(',
    '.toolbar .field:has(>input[type=search])>label',
    # Additional broad trailing-wildcard / bare-tag / root-ancestor rules removed in #5107
    '.schedule-view[aria-busy="true"] :has(',
    'html:has(.selection-bar:not([hidden]))',
    '.page-planner:has(.selection-bar:not([hidden]))',
    'body:has(.sidebar-bottom .account-button[aria-expanded=true])',
    '.sheet-grid tbody tr:has(+.sheet-group-',
    '.plain-table tr:has(.dt-wrap .rule-scope)>td',
    ':is(.fx-verdict-words,.fx-answer):has(>[data-help])>strong',
    '.wk-layout:has(>.wk-panel)',
    '.wk-layout:not(:has(>.wk-panel))',
    '.wk-cell:has(.iss-mark,.pchip.gap)>.wk-coverage-state>[aria-hidden]',
    ':has(>.icon)>.label',
)

# Exact allowlist of remaining `:has()`-before-subject selectors (including the 5 explicitly excluded Rules-page lane
# items and narrowly scoped, non-plentiful component subjects). Removing entries from CSS shrinks this list; adding new
# broad `:has()`-before-subject rules fails CI.
ALLOWED_HAS_BEFORE_SUBJECT = {
    'app.css': {
        'form:has([data-not-loaded]) [data-list-failed]',
        '.date-box:has(>.date-text:disabled,>.date-text[readonly]:not([data-sent]))>.date-open',
        '.date-box:has(>.date-open[aria-expanded=true])>.date-text',
        '.config-side:has(>.config-here)>.config-nav',
        '.rota-status:has(>.icon) .dot',
        '.dt-toolbar.planner-toolbar:has(>.dt-tool:nth-of-type(5))>.dt-search-wrap',
        '.wk-cell:has(>.wk-check-hit)>.wk-cell-mark',
        ':is(.pchip,.wl-line):has(>.iss-mark)>.pchip-more',
        ':is(.pchip,.wl-line):has(>.iss-mark>.iss-n)>.pchip-more',
        'html:has(>body>dialog:modal) .page.page-contained',
        '.page-planner:not(:has(.wk-scroller,.wk-content .table-scroll,:is(.wk,.wk-content)>:is(.tl,.ppl))) .planner-main',
        '.page-planner:has(.wk-scroller,.wk-content .table-scroll,:is(.wk,.wk-content)>:is(.tl,.ppl)) :is(.wk-panel,.rk-panel)',
        '.page-planner:has(.wk-scroller,.wk-content .table-scroll,:is(.wk,.wk-content)>:is(.tl,.ppl)) .auto-panel',
        '.planner-bar:has([data-rota-tools])>:is(.auto-button,[data-at-once],.icon-button[aria-label="How to read this schedule"])',
        '.planner-bar:has([data-rota-tools])>.actions>[data-step]:not([aria-busy=true],:has(+.why-unavailable button))',
        '.planner-bar:has([data-rota-tools])>.actions>[data-step]:not([aria-busy=true])+.why-unavailable:not(:has(button))',
        '.people-grid.uniform .pg-cell:has(>.pg-chip)>.pg-pt',
        '.people-grid.uniform .pg-cell:not(.two):has(>.pg-chip)>.pg-pt',
        '.topbar:not(.has-planner):has(.page-actions>:not(.icon-button))>.actions',
        '.dt-toolbar:has(>[data-toolbar-slot="context"])>.dt-saved',
        '.dt-toolbar:not(.planner-toolbar):has(>.dt-saved):has(>.request-wishes)>.dt-saved',
        '.panel .dt-toolbar:not(.planner-toolbar):has(>.dt-saved ~ .dt-tool ~ .dt-tool ~ .dt-tool ~ .dt-tool)>.dt-saved',
        '.topbar:has(.page-actions .field) .page-actions',
        '.fx-section:not(.folded):has(>.empty-state)>.fx-head .fx-answer',
        '.home-grid:has(.home-today,>.home-weeks) .home-side',
        '.home-grid:has(>.home-weeks)>.home-side',
        '.home-grid:has(>.home-weeks):not(:has(>.home-main>.panel:not([hidden])))>.home-weeks',
        '.home-grid:has(.home-hero[data-none])>.home-main:not(:has(>.panel:not([hidden])))',
        '.home-month:not(:has(.link-button))>.home-bar',
        '#main:has(>.stale-banner) .home-offline',
        '.home-duties li:has(.home-duty-more)>.home-day',
        '.home-duties li:has(.home-duty-more)>.home-clinic',
        '.home-duties li:has(.home-duty-more)>.home-duty-turnaround',
        '.hw:has(.hw-day:not(.past) .hw-item) .hw-day.past',
        'body:has(.dock-panel) .requests .dt-table td.dt-actions-col>:is(.button,.why-unavailable)',
        'body:has(.dock-panel) .requests .dt-table :is(th,td):is(.dt-actions-col,[data-col=when],[data-col=status])',
        'body:has(.dock-panel) .requests .dt-table td .request-icon',
        '.request-kinds:has(input:checked):not(.choosing)>.request-kind:not(:has(input:checked))',
        '.request-kinds:has(input:checked):not(.choosing)>.request-kind-change',
        '.page-planner:not(:has(.wk-scroller,.wk-content .table-scroll,:is(.wk,.wk-content)>:is(.tl,.ppl))) .view-legend',
        '.page-planner.has-selection-bar:not(:has(.wk-scroller,.wk-content .table-scroll,:is(.wk,.wk-content)>:is(.tl,.ppl))) .view-legend',
        '.export-preview>.export-doc:has(>.export-page:nth-child(9))>.export-page',
        '.export-left:has(>.export-set-box:not([hidden]))>.export-preview',
        '.export-foot:not(:has(>.export-key))>.export-foot-right',
        '.dialog:has(.export-studio)>.dialog-head',
        '.dialog:has(.export-studio) #toast-tray',
        '.export-left:has(>.export-group-pick:not([hidden]))>.export-set-box',
        '.export-left:has(>.export-group-pick:not([hidden]))>.export-preview',
        '.export-studio .export-left:not(:has(>.export-set-box:not([hidden])))>.export-preview',
        '[data-table=rule-line-db] .dt-table th:has(>.dt-resize)>.dt-sort',
        '[data-table=rule-line-db] .dt-table th:has(>.dt-resize)>.dt-sort>.dt-col-caret',
        '.wk-day:has(>.dt-resize)>.wk-more',
        ':root .wk-cell>.team-box.wk-first:has(~.wk-cell-mark)>.tm-row:first-child',
    },
    'schedule_teams.css': {
        '.ag-item:has(.ag-teams)>.ag-open',
    },
    'wb_rules.css': {
        '.wr-cols:has(>.wr-nav[hidden])>.wr-split.is-nav',
        '.wr-nav:has(.wr-tick input:is(:checked,:indeterminate)) .wr-tick>.dt-check-hit',
        '.wr-tick:is(:hover,:has(input:focus-visible))>button>svg:first-child',
        '.wr-nav:has(.wr-tick input:is(:checked,:indeterminate)) .wr-tick>button>svg:first-child',
        '.wr-who:not(:has(>.pill-list~*))>.pill-list>.pill-item>:is(.rp,.tag-chip)',
        '.wr-card:has(>.wr-says>small)>.wr-no',
    },
    'wb_schedule.css': {
        '.wb-schedule .wk-head .wk-day-top:not(:has(.wk-wish))>.wg-away',
        '.wb-schedule .wk-head .wg-slim:has(.wk-wish):has(.wg-away) .wk-bar',
        '.wb-schedule .wk-grid:not(.mo):not(:has(.wk-check:checked)) .wk-cell:not(:hover,:focus-within)>.wk-check-hit',
        '.wb-schedule .wk-grid:not(.mo) .wk-cell:has(>.wk-cell-mark)>.wk-check-hit',
        '.wb-schedule .wk-grid:not(.mo) .wk-cell:has(>.wk-check-hit)>.wk-cell-mark',
        '.wb-schedule .sg-grid .pg-chip:has(>.clash-tag)>.wb-icon',
        '.wb-schedule .sg-grid .pg-chip:has(>.iss-mark)>.wb-icon',
        '.wb-schedule .sg-grid.uniform .pg-cell:has(>.pg-chip)>.pg-pt',
        '.wb-schedule .pg-cell:where(:not(:has(+.pg-cell+.pg-cell>.pg-rot.on)))>.pg-rot.named',
        '.wb-schedule .pg-cell:where(:not(:has(+.pg-cell>.pg-rot.on)))>.pg-rot.named',
        '.wg-split:has(>.wg-bench.right)>.wk-scroller',
        '.wb-schedule .wk-day:has(>.dt-resize)>.wk-more',
    },
    'workbench.css': {
        '.wb-pair:has(>.wb-chips)>:is(.wb-pair-name,.wb-ib)',
    },
}


def test_replaced_broad_has_patterns_do_not_return():
    hits = [
        f'{sheet}: {pattern}'
        for sheet, css in SHEETS.items()
        for pattern in FORBIDDEN_PATTERNS
        if pattern in css
    ]
    assert not hits, 'Replaced broad :has() pattern returned:\n' + '\n'.join(hits)


def test_no_new_has_before_subject_selectors_introduced():
    unexpected = []
    for sheet, css in SHEETS.items():
        allowed = ALLOWED_HAS_BEFORE_SUBJECT.get(sheet, set())
        for sel in selectors(css):
            if ':has(' not in sel:
                continue
            *before, _subject = compounds(sel)
            if any(':has(' in c for c in before) and sel not in allowed:
                unexpected.append(f'{sheet}: {sel}')
    assert not unexpected, (
        'New :has()-before-subject selector introduced; use an explicit state class or subject :has() instead:\n'
        + '\n'.join(unexpected)
    )


def test_explicit_class_sync_helpers_work_in_compiled_web_modules(client_modules):
    """Verify compiled JS helpers (`syncContainedLayout`, `syncSectionHeadActions`, `sectionHead`, `tabs`,
    `selectionBar`) keep their explicit CSS classes in sync across state transitions."""
    script = f"""
class ClassList {{
  constructor(el) {{ this.el = el; this.set = new Set(); }}
  _sync() {{ this.el._className = [...this.set].join(' '); }}
  add(...cs) {{ for (const c of cs) for (const part of String(c).split(/\\s+/)) if (part) this.set.add(part); this._sync(); }}
  remove(...cs) {{ for (const c of cs) this.set.delete(c); this._sync(); }}
  contains(c) {{ return this.set.has(c); }}
  toggle(c, force) {{
    const on = force === undefined ? !this.set.has(c) : Boolean(force);
    if (on) this.set.add(c); else this.set.delete(c);
    this._sync();
    return on;
  }}
}}
class FakeEl {{
  constructor(tag) {{
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentElement = null;
    this.attrs = new Map();
    this.dataset = {{}};
    this.style = {{ setProperty() {{}}, removeProperty() {{}} }};
    this.classList = new ClassList(this);
    this._className = '';
    this.hidden = false;
    this.isConnected = false;
    this._text = '';
  }}
  get className() {{ return this._className; }}
  set className(v) {{ this.classList.set = new Set(String(v || '').split(/\\s+/).filter(Boolean)); this._className = [...this.classList.set].join(' '); }}
  get textContent() {{ return this._text || this.children.map(c => c.textContent || '').join(''); }}
  set textContent(v) {{ this._text = String(v); this.children = []; }}
  get childNodes() {{ return this.children; }}
  setAttribute(k, v) {{
    if (k === 'class') this.className = v;
    else if (k === 'id') this.id = v;
    else if (k.startsWith('data-')) this.dataset[k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = String(v);
    this.attrs.set(k, String(v));
  }}
  getAttribute(k) {{ return k === 'id' ? (this.id ?? null) : (this.attrs.get(k) ?? null); }}
  hasAttribute(k) {{ return k === 'hidden' ? this.hidden : this.attrs.has(k); }}
  removeAttribute(k) {{ this.attrs.delete(k); }}
  addEventListener() {{}}
  removeEventListener() {{}}
  get scrollWidth() {{ return 100; }}
  get clientWidth() {{ return 400; }}
  getBoundingClientRect() {{ return {{ left: 0, width: 400, top: 0, height: 40 }}; }}
  contains(node) {{ let cur = node; while (cur) {{ if (cur === this) return true; cur = cur.parentElement; }} return false; }}
  closest(sel) {{ let cur = this; while (cur) {{ if (cur.matches && cur.matches(sel)) return cur; cur = cur.parentElement; }} return null; }}
  _connect(on) {{ this.isConnected = on; for (const c of this.children) if (c instanceof FakeEl) c._connect(on); }}
  append(...nodes) {{
    for (const n of nodes) {{
      if (n == null || n === false || n === '') continue;
      if (n instanceof FakeEl) {{ n.parentElement = this; n._connect(this.isConnected); this.children.push(n); }}
      else this.children.push({{ textContent: String(n) }});
    }}
  }}
  replaceChildren(...nodes) {{ this.children = []; this._text = ''; this.append(...nodes); }}
  matches(sel) {{
    if (sel === '.button') return this.classList.contains('button');
    if (sel === '.rt') return this.classList.contains('rt');
    if (sel === '.dt-body') return this.classList.contains('dt-body');
    if (sel === '.table-scroll') return this.classList.contains('table-scroll');
    if (sel === '[data-table=rule-line-db]') return this.attrs.get('data-table') === 'rule-line-db';
    if (sel === ':is(.rc-waiting,.rl-sec,.notice)') return this.classList.contains('rc-waiting') || this.classList.contains('rl-sec') || this.classList.contains('notice');
    if (sel === '.wraps-rt,.wraps-lines,.wraps-lines-any') return this.classList.contains('wraps-rt') || this.classList.contains('wraps-lines') || this.classList.contains('wraps-lines-any');
    if (sel === '.wraps-rt,.wraps-lines,.wraps-lines-any,.has-table-scroll') return this.classList.contains('wraps-rt') || this.classList.contains('wraps-lines') || this.classList.contains('wraps-lines-any') || this.classList.contains('has-table-scroll');
    if (sel === '.selection-bar:not([hidden])') return this.classList.contains('selection-bar') && !this.hidden;
    if (sel === '.page-planner') return this.classList.contains('page-planner');
    if (sel === '.label,svg') return this.classList.contains('label') || this.tagName === 'SVG';
    return false;
  }}
  _all(pred, out = []) {{
    for (const c of this.children) {{
      if (c instanceof FakeEl) {{ if (pred(c)) out.push(c); c._all(pred, out); }}
    }}
    return out;
  }}
  querySelectorAll(sel) {{
    if (sel.startsWith(':scope>')) {{
      const chain = sel.slice(':scope>'.length).split('>');
      let cur = [this];
      for (const step of chain) {{
        const next = [];
        for (const el of cur) for (const c of el.children) {{
          if (!(c instanceof FakeEl)) continue;
          if (step === 'div' ? c.tagName === 'DIV' : c.matches(step)) next.push(c);
        }}
        cur = next;
      }}
      return cur;
    }}
    return this._all(el => el.matches(sel));
  }}
  querySelector(sel) {{ return this.querySelectorAll(sel)[0] || null; }}
}}
const rootDoc = new FakeEl('html');
rootDoc.isConnected = true;
const body = new FakeEl('body');
rootDoc.append(body);
globalThis.HTMLElement = FakeEl;
globalThis.Element = FakeEl;
globalThis.Node = FakeEl;
globalThis.ResizeObserver = class {{ observe() {{}} disconnect() {{}} }};
globalThis.requestAnimationFrame = () => 1;
globalThis.cancelAnimationFrame = () => {{}};
globalThis.location = {{ hash: '#rules' }};
globalThis.window = {{ addEventListener() {{}}, matchMedia: () => ({{ matches: false }}) }};
globalThis.document = {{
  documentElement: rootDoc,
  body,
  activeElement: body,
  createElement: tag => new FakeEl(tag),
  createElementNS: (_ns, tag) => new FakeEl(tag),
  createTextNode: text => ({{ textContent: String(text) }}),
  addEventListener() {{}},
  querySelector: sel => rootDoc.querySelector(sel),
  querySelectorAll: sel => rootDoc.querySelectorAll(sel),
}};
const dom = await import({json.dumps((client_modules / 'dom.js').as_uri())});
const selMod = await import({json.dumps((client_modules / 'selection_bar.js').as_uri())});

// 1. syncContainedLayout on Rules (.rt) and rule-line-db (.table-scroll + extra notice)
const main = dom.el('main', {{ id: 'main', class: 'page page-contained' }});
const frame = dom.el('div', {{}});
const content = dom.el('div', {{}});
const rt = dom.el('div', {{ class: 'rt' }});
content.append(rt);
frame.append(content);
main.append(frame);
dom.syncContainedLayout(main);
const rtState = {{
  hasRt: main.classList.contains('has-rt'),
  frameWraps: frame.classList.contains('wraps-rt'),
  contentWraps: content.classList.contains('wraps-rt'),
  hasExtra: main.classList.contains('has-contained-extra'),
}};

// Switch to rule-line-db with table-scroll, then add a .notice
const dt = dom.el('div', {{ 'data-table': 'rule-line-db' }});
const dtBody = dom.el('div', {{ class: 'dt-body' }}, dom.el('div', {{ class: 'table-scroll' }}));
dt.append(dtBody);
content.replaceChildren(dt);
dom.syncContainedLayout(main);
const linesClean = {{
  hasLines: main.classList.contains('has-lines'),
  hasScroll: main.classList.contains('has-lines-scroll'),
  hasExtra: main.classList.contains('has-contained-extra'),
  frameWrapsLines: frame.classList.contains('wraps-lines'),
  dtHasScroll: dt.classList.contains('has-table-scroll'),
}};
content.append(dom.el('div', {{ class: 'notice' }}));
dom.syncContainedLayout(main);
const linesWithNotice = {{
  hasScroll: main.classList.contains('has-lines-scroll'),
  hasExtra: main.classList.contains('has-contained-extra'),
  frameWrapsLines: frame.classList.contains('wraps-lines'),
  frameWrapsLinesAny: frame.classList.contains('wraps-lines-any'),
}};

// 2. sectionHead button counts (1, 2, 3 buttons)
const mkBtn = label => dom.el('button', {{ type: 'button', class: 'button secondary' }}, label);
const h1 = dom.sectionHead('One', '', mkBtn('Add'));
const h2 = dom.sectionHead('Two', '', mkBtn('Add'), mkBtn('Edit'));
const h3 = dom.sectionHead('Three', '', mkBtn('Add'), mkBtn('Edit'), mkBtn('Delete'));
const headCounts = [h1, h2, h3].map(h => {{
  const acts = h.children[1];
  return [acts.classList.contains('has-2-buttons'), acts.classList.contains('has-3-buttons')];
}});

// 3. tabs() is-crowded at 8 vs 9 tabs
const t8 = dom.tabs('Eight', Array.from({{ length: 8 }}, (_, i) => ['k' + i, 'T' + i, () => dom.el('div')]));
const t9 = dom.tabs('Nine', Array.from({{ length: 9 }}, (_, i) => ['k' + i, 'T' + i, () => dom.el('div')]));
const tabsCrowded = [t8.children[0].classList.contains('is-crowded'), t9.children[0].classList.contains('is-crowded')];

// 4. selectionBar toggles has-selection-bar on <html> and .page-planner
const planner = dom.el('div', {{ class: 'page page-planner' }});
const bar = selMod.selectionBar({{ label: 'Selected' }});
planner.append(bar.root);
body.append(planner);
bar.show({{ count: 2, noun: ['item', 'items'], key: '1,2', actions: [], clear: () => {{}} }});
const selShown = [rootDoc.classList.contains('has-selection-bar'), planner.classList.contains('has-selection-bar')];
bar.show(null);
const selHidden = [rootDoc.classList.contains('has-selection-bar'), planner.classList.contains('has-selection-bar')];

console.log(JSON.stringify({{ rtState, linesClean, linesWithNotice, headCounts, tabsCrowded, selShown, selHidden }}));
process.exit(0);
"""
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    got = json.loads(done.stdout.strip().splitlines()[-1])
    assert got['rtState'] == {'hasRt': True, 'frameWraps': True, 'contentWraps': True, 'hasExtra': False}
    assert got['linesClean'] == {
        'hasLines': True, 'hasScroll': True, 'hasExtra': False, 'frameWrapsLines': True, 'dtHasScroll': True,
    }
    assert got['linesWithNotice'] == {
        'hasScroll': True, 'hasExtra': True, 'frameWrapsLines': False, 'frameWrapsLinesAny': True,
    }
    assert got['headCounts'] == [[False, False], [True, False], [True, True]]
    assert got['tabsCrowded'] == [False, True]
    assert got['selShown'] == [True, True]
    assert got['selHidden'] == [False, False]
