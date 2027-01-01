"""Week group heads use the shared cut-only tooltip (no native title), on hover and keyboard focus."""
import json
import subprocess

from tests.test_client_form_answers import FORM_DOM


TIP_EXT = r"""
globalThis.Element = N;
globalThis.HTMLElement = N;
globalThis.HTMLAnchorElement = class extends N {};
globalThis.cancelAnimationFrame = clearTimeout;
globalThis.requestAnimationFrame = fn => setTimeout(fn, 0);
globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
globalThis.MutationObserver = class { observe() {} disconnect() {} };
globalThis.getComputedStyle = el => ({display: el._display || 'block', getPropertyValue: () => ''});
globalThis.PointerEvent = class PointerEvent extends Event {
  constructor(type, init = {}) {
    super(type, init);
    this.pointerType = init.pointerType || 'mouse';
    this.clientX = init.clientX ?? 0;
    this.clientY = init.clientY ?? 0;
    this.relatedTarget = init.relatedTarget || null;
  }
};
globalThis.FocusEvent = class FocusEvent extends Event {
  constructor(type, init = {}) {
    super(type, init);
    this.relatedTarget = init.relatedTarget || null;
  }
};
globalThis.KeyboardEvent = class KeyboardEvent extends Event {
  constructor(type, init = {}) {
    super(type, init);
    this.key = init.key || '';
    this.altKey = !!init.altKey;
    this.ctrlKey = !!init.ctrlKey;
    this.metaKey = !!init.metaKey;
    this.shiftKey = !!init.shiftKey;
  }
};
document.elementFromPoint = () => null;
const docEvents = new EventTarget();
document.addEventListener = (t, fn, opts) => docEvents.addEventListener(t, fn, opts);
document.removeEventListener = (t, fn, opts) => docEvents.removeEventListener(t, fn, opts);
document.dispatchEvent = e => {
  if (!e._target) {
    Object.defineProperty(e, 'target', {value: document, configurable: true});
    e._target = document;
  }
  return docEvents.dispatchEvent(e);
};
Object.defineProperty(N.prototype, 'nodeType', {
  get() { return this.tagName === '#TEXT' ? 3 : 1; },
});
Object.defineProperty(N.prototype, 'firstElementChild', {
  get() { return this.children[0] || null; },
});
N.prototype.getClientRects = function() { return this.isConnected ? [{}] : []; };
N.prototype.getBoundingClientRect = function() {
  return this._rect || {left: 10, top: 10, right: 170, bottom: 42, width: 160, height: 32};
};
Object.defineProperty(N.prototype, 'title', {
  get() { return this.getAttribute('title') || ''; },
  set(v) { this.setAttribute('title', v); },
});
const rawSet = N.prototype.setAttribute, rawRem = N.prototype.removeAttribute;
const camel = k => k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
N.prototype.setAttribute = function(k, v) {
  rawSet.call(this, k, v);
  if (k.startsWith('data-')) this.dataset[camel(k)] = String(v);
};
N.prototype.removeAttribute = function(k) {
  rawRem.call(this, k);
  if (k.startsWith('data-')) delete this.dataset[camel(k)];
};
const baseMatches = N.prototype.matches;
N.prototype.matches = function(s) {
  return s.split(',').some(part => {
    const last = part.trim().replace(/^:scope>/, '').split(/[\s>]+/).at(-1);
    if (!last) return false;
    let rest = last;
    if (rest.includes(':focus-visible')) {
      if (!this._focusVisible) return false;
      rest = rest.replace(':focus-visible', '');
    }
    if (rest.includes(':hover')) {
      if (!this._hover) return false;
      rest = rest.replace(':hover', '');
    }
    const wants = [...rest.matchAll(/\[([\w-]+)(?:(\^?=)"?([^"\]]*)"?)?\]/g)];
    if (!wants.every(([, k, op, v]) => {
      const have = this.getAttribute(k);
      if (have == null) return false;
      if (!op) return true;
      return op === '=' ? have === v : have.startsWith(v);
    })) return false;
    const stripped = rest.replace(/\[[\w-]+(?:\^?=[^\]]*)?\]/g, '');
    return stripped ? baseMatches.call(this, stripped) : true;
  });
};
const rawDispatch = EventTarget.prototype.dispatchEvent;
N.prototype.dispatchEvent = function(e) {
  if (!e._target) {
    Object.defineProperty(e, 'target', {value: this, configurable: true});
    e._target = this;
  }
  const r = rawDispatch.call(this, e);
  if (e.bubbles && !e.cancelBubble) {
    if (this.parentElement) this.parentElement.dispatchEvent(e);
    else if (this.isConnected) docEvents.dispatchEvent(e);
  }
  return r;
};
"""


def run_node(client_modules, body):
    script = (
        FORM_DOM
        + TIP_EXT
        + body
        .replace('DOM_URL', json.dumps((client_modules / 'dom.js').as_uri()))
        .replace('PLANNER_WEEK', json.dumps((client_modules / 'planner_week.js').as_uri()))
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_week_group_heads_use_shared_cut_tip_on_hover_and_focus_without_title(client_modules):
    got = run_node(client_modules, r"""
const origSetTimeout = globalThis.setTimeout;
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout: (fn, ms) => origSetTimeout(fn, Math.min(ms ?? 0, 5)),
  clearTimeout,
  innerHeight: 900,
  innerWidth: 1440,
  scrollY: 0,
  scrollX: 0,
  matchMedia: () => ({matches: false, addEventListener() {}}),
});
const dom = await import(DOM_URL);
const pw = await import(PLANNER_WEEK);
dom.enhanceTooltips();

const LONG_GROUP = 'Extended Outpatient Assessment And Diagnostic Services Unit';
const LONG_SUB = 'Extended Diagnostic Subunit Overflow Label';
pw.weekView.groupBy = 'service';
pw.weekView.thenBy = 'location';

const gridCtx = {
  me: {organisation: {timezone: 'UTC', week_start: 6}, person_id: null},
  catalogues: {
    people: [],
    locations: [{id: 'l1', name: LONG_SUB}],
    services: [{id: 'sv1', name: LONG_GROUP}],
    assignment_types: [],
    memberships: [],
    categories: [],
  },
};
const data = {
  workspace: {id: 'w1', revision: 1, status: 'draft', starts_on: '2026-10-04', ends_on: '2026-10-11', validation: {findings: [], coverage: []}},
  shifts: [{
    id: 's1', workspace_id: 'w1', assignment_type_id: 't1', location_id: 'l1', service_ids: ['sv1'],
    start: '2026-10-04T08:00:00Z', end: '2026-10-04T12:00:00Z',
    locked: false, cancelled: false, closed: false, attributes: {},
    type_snapshot: {name: 'Morning clinic', definition: {fields: [], requirements: [{minimum: 1}]}},
    participants: [],
  }],
  wishes: [],
};
const period = {days: ['2026-10-04', '2026-10-05'], page: 0, has_previous: false, has_next: false, unit: 'week'};
const root = pw.weekGrid(gridCtx, data, data.shifts, period, () => {}, {
  name: p => p?.display_name || '', code: () => 'P1', details: () => {}, dnd: n => n, proposal: null,
  editable: true, fresh: true, selected: new Set(), onSelect: () => {}, refresh: async () => {}, tallies: true,
  live: () => data,
});
body.append(root);

const heads = [...root.querySelectorAll('.wk-group-head')];
const mainToggle = heads[0].querySelector('.wk-toggle');
const mainLabel = mainToggle.querySelector('strong.clamp-2');
const subToggle = heads[1].querySelector('.wk-toggle');
const subLabel = subToggle.querySelector('strong.clamp-2');

const titlesInHeads = heads.flatMap(h => [h, ...h.querySelectorAll('*')].filter(n => n.getAttribute('title') != null).length);
const extraTabStops = mainToggle.querySelectorAll('[tabindex]').length;

const waitTip = () => new Promise(r => origSetTimeout(r, 20));
const tipText = () => body.querySelector('.help-tooltip[role=tooltip]')?.textContent || null;
const reset = () => {
  dom.dropHoverCard();
  for (const n of [mainToggle, mainLabel, subToggle, subLabel]) {
    n._hover = false;
    n._focusVisible = false;
  }
  document.activeElement = body;
};
const setMetrics = (el, cw, sw, ch, sh) => {
  el.clientWidth = cw;
  el.scrollWidth = sw;
  el.clientHeight = ch;
  el.scrollHeight = sh;
};
const hoverOver = async (el, x = 20, y = 20) => {
  reset();
  el._hover = true;
  el.dispatchEvent(new PointerEvent('pointerover', {bubbles: true, pointerType: 'mouse', clientX: x, clientY: y}));
  await waitTip();
  return {tip: tipText(), describedBy: mainToggle.getAttribute('aria-describedby')};
};
const keyFocus = async (el) => {
  reset();
  document.dispatchEvent(new KeyboardEvent('keydown', {bubbles: true, key: 'Tab'}));
  document.activeElement = el;
  el._focusVisible = true;
  el.dispatchEvent(new FocusEvent('focusin', {bubbles: true}));
  await waitTip();
  return {tip: tipText(), describedBy: el.getAttribute('aria-describedby')};
};

// 1. Uncut: neither hover nor keyboard focus shows a tip.
setMetrics(mainLabel, 160, 160, 32, 32);
const uncutHoverLabel = await hoverOver(mainLabel);
const uncutHoverToggle = await hoverOver(mainToggle);
const uncutFocusExpanded = await keyFocus(mainToggle);

// 2. Subpixel 1px tolerance: still uncut, no tip.
setMetrics(mainLabel, 160, 161, 32, 33);
const subpixelHover = await hoverOver(mainLabel);
const subpixelFocus = await keyFocus(mainToggle);

// 3. Vertically cut (2-line clamp: scrollHeight > clientHeight + 1): tip on hover and keyboard focus (expanded and collapsed).
setMetrics(mainLabel, 160, 160, 32, 52);
const clampHoverLabel = await hoverOver(mainLabel);
const clampHoverToggle = await hoverOver(mainToggle);
const clampFocusExpanded = await keyFocus(mainToggle);
mainToggle.setAttribute('aria-expanded', 'false');
const clampFocusCollapsed = await keyFocus(mainToggle);
window.dispatchEvent(new KeyboardEvent('keydown', {bubbles: true, key: 'Escape'}));
const afterEscape = tipText();
mainToggle.dispatchEvent(new FocusEvent('focusout', {bubbles: true, relatedTarget: body}));
mainToggle.setAttribute('aria-expanded', 'true');

// 4. Horizontally cut (scrollWidth > clientWidth + 1): tip on hover and keyboard focus.
setMetrics(mainLabel, 160, 240, 16, 16);
const wideHoverLabel = await hoverOver(mainLabel);
const wideFocusExpanded = await keyFocus(mainToggle);

// 5. Subgroup head behaves identically.
setMetrics(subLabel, 140, 140, 32, 50);
const subFocus = await keyFocus(subToggle);

// 6. Expanded popup triggers still stay quiet while open.
const popupBtn = dom.el('button', {type: 'button', 'aria-haspopup': 'dialog', 'aria-expanded': 'true', 'data-tip': 'Popup details'}, 'Open');
body.append(popupBtn);
const popupFocus = await keyFocus(popupBtn);

console.log(JSON.stringify({
  headCount: heads.length,
  titlesInHeads,
  extraTabStops,
  mainCtip: mainToggle.getAttribute('data-ctip'),
  subCtip: subToggle.getAttribute('data-ctip'),
  mainExpanded: mainToggle.getAttribute('aria-expanded'),
  uncutHoverLabel,
  uncutHoverToggle,
  uncutFocusExpanded,
  subpixelHover,
  subpixelFocus,
  clampHoverLabel,
  clampHoverToggle,
  clampFocusExpanded,
  clampFocusCollapsed,
  afterEscape,
  wideHoverLabel,
  wideFocusExpanded,
  subFocus,
  popupFocus,
}));
process.exit(0);
""")
    long_group = 'Extended Outpatient Assessment And Diagnostic Services Unit'
    long_sub = 'Extended Diagnostic Subunit Overflow Label'
    assert got['headCount'] == 2
    assert got['titlesInHeads'] == [0, 0]
    assert got['extraTabStops'] == 0
    assert got['mainCtip'] == long_group
    assert got['subCtip'] == long_sub
    assert got['mainExpanded'] == 'true'

    assert got['uncutHoverLabel']['tip'] is None
    assert got['uncutHoverToggle']['tip'] is None
    assert got['uncutFocusExpanded']['tip'] is None
    assert got['subpixelHover']['tip'] is None
    assert got['subpixelFocus']['tip'] is None

    assert got['clampHoverLabel']['tip'] == long_group
    assert got['clampHoverLabel']['describedBy']
    assert got['clampHoverToggle']['tip'] == long_group
    assert got['clampFocusExpanded']['tip'] == long_group
    assert got['clampFocusExpanded']['describedBy']
    assert got['clampFocusCollapsed']['tip'] == long_group
    assert got['afterEscape'] is None

    assert got['wideHoverLabel']['tip'] == long_group
    assert got['wideFocusExpanded']['tip'] == long_group
    assert got['subFocus']['tip'] == long_sub
    assert got['popupFocus']['tip'] is None


def test_a_mouse_that_moves_again_within_what_it_rested_on_shows_its_card(client_modules):
    """After a press the thing that comes to lie under the still mouse shows no card. The mouse moves on inside it: the browser
    sends no pointerover for that, and the card comes all the same. What was pressed itself stays bare until the mouse leaves."""
    got = run_node(client_modules, r"""
globalThis.window = Object.assign(new EventTarget(), {setTimeout: (fn, ms) => setTimeout(fn, Math.min(ms ?? 0, 5)), clearTimeout,
  innerHeight: 900, innerWidth: 1440, scrollY: 0, scrollX: 0, matchMedia: () => ({matches: false, addEventListener() {}})});
const dom = await import(DOM_URL);
dom.enhanceTooltips();
const name = dom.el('button', {type: 'button'}, 'F. Quinn'), pressed = dom.el('button', {type: 'button'}, 'Comfortable');
document.body.append(name, pressed);
for (const n of [name, pressed]) dom.hoverCard(n, () => [dom.el('strong', {}, n.textContent)], 0);
const send = (type, n, x, y) => n.dispatchEvent(Object.assign(new Event(type, {bubbles: true}), {pointerType: 'mouse', clientX: x, clientY: y}));
const wait = () => new Promise(r => setTimeout(r, 40)), cards = () => document.body.querySelectorAll('.hovercard').map(n => n.textContent);
const seen = {};
send('pointerover', pressed, 279, 631); send('pointermove', pressed, 279, 631); send('pointerdown', pressed, 279, 631); send('click', pressed, 279, 631);
send('pointermove', pressed, 270, 631); await wait(); seen.pressed = cards();
send('pointerdown', pressed, 279, 631); send('click', pressed, 279, 631); send('pointerout', pressed, 279, 631);
send('pointerover', name, 279, 631); send('pointermove', name, 279, 631); await wait(); seen.rests = cards();
send('pointermove', name, 250, 623); await wait(); seen.moves = cards();
console.log(JSON.stringify(seen));
process.exit(0);
""")
    assert got == {'pressed': [], 'rests': [], 'moves': ['F. Quinn']}


def test_global_status_strip_visibility_change_suppresses_resting_hover(client_modules):
    """When the shell status strip appears or hides and shifts the workspace under a resting pointer, a different row
    sliding under the same coordinates must not open its hovercard until the pointer actually moves."""
    strip_url = json.dumps((client_modules / 'status_strip.js').as_uri())
    got = run_node(client_modules, f"""
globalThis.window = Object.assign(new EventTarget(), {{setTimeout: (fn, ms) => setTimeout(fn, Math.min(ms ?? 0, 5)), clearTimeout,
  innerHeight: 900, innerWidth: 1440, scrollY: 0, scrollX: 0, matchMedia: () => ({{matches: false, addEventListener() {{}}}})}});
const dom = await import(DOM_URL);
const {{globalStatusStrip}} = await import({strip_url});
dom.enhanceTooltips();
const strip = globalStatusStrip({{organisation: {{name: 'Org'}}, department: {{name: 'Dept'}}}}, 'UTC', () => {{}});
const target = dom.el('strong', {{}}, 'Maria');
const adjacent = dom.el('div', {{class: 'pg-name'}}, 'Staff 03');
document.body.append(strip, target, adjacent);
dom.hoverCard(target, () => [dom.el('strong', {{class: 'who-name'}}, 'Maria')], 0, {{cls: 'who-card'}});
dom.hoverCard(adjacent, () => [dom.el('strong', {{}}, 'Staff 03')], 0);
const send = (type, n, x, y, rel = null) => n.dispatchEvent(Object.assign(new Event(type, {{bubbles: true}}), {{pointerType: 'mouse', clientX: x, clientY: y, relatedTarget: rel}}));
const wait = () => new Promise(r => setTimeout(r, 40)), cards = () => document.body.querySelectorAll('.hovercard').map(n => n.textContent);
send('pointerover', target, 184, 369); send('pointermove', target, 184, 369); await wait();
const beforeShift = cards();
window.dispatchEvent(new CustomEvent('api-status', {{detail: {{status: 0, ux: 'network'}}}}));
send('pointerout', target, 184, 369, adjacent); send('pointerover', adjacent, 184, 369, target); await wait();
const afterShowShift = cards();
send('pointerover', target, 184, 369); send('pointermove', target, 184, 336); await wait();
const afterMoveToTarget = cards();
window.dispatchEvent(new CustomEvent('api-status-clear'));
send('pointerout', target, 184, 336, adjacent); send('pointerover', adjacent, 184, 336, target); await wait();
const afterHideShift = cards();
send('pointermove', target, 184, 300); await wait();
const afterRealMove = cards();
console.log(JSON.stringify({{beforeShift, afterShowShift, afterMoveToTarget, afterHideShift, afterRealMove}}));
process.exit(0);
""")
    assert got == {
        'beforeShift': ['Maria'],
        'afterShowShift': [],
        'afterMoveToTarget': ['Maria'],
        'afterHideShift': [],
        'afterRealMove': ['Maria'],
    }


def test_status_strip_draws_only_the_latest_api_status_when_a_press_ends(client_modules):
    strip_url = json.dumps((client_modules / 'status_strip.js').as_uri())
    got = run_node(client_modules, f"""
globalThis.window = Object.assign(new EventTarget(), {{setTimeout, clearTimeout}});
const dom = await import(DOM_URL);
const {{globalStatusStrip}} = await import({strip_url});
const strip = globalStatusStrip(ctx.me, 'UTC', () => {{}}), button = dom.el('button', {{}}, 'Duty');
body.append(dom.el('div', {{class: 'shell'}}, dom.el('div', {{class: 'workspace-shell'}}, strip, button)));
const press = () => button.dispatchEvent(new KeyboardEvent('keydown', {{key: ' ', bubbles: true}}));
const release = () => {{
  button.dispatchEvent(new KeyboardEvent('keyup', {{key: ' ', bubbles: true}}));
  return new Promise(done => dom.whenPressEnds(button, done));
}};
const status = ux => window.dispatchEvent(new CustomEvent('api-status', {{detail: {{ux}}}}));
const clear = () => window.dispatchEvent(new Event('api-status-clear'));
const seen = [], sample = () => seen.push(strip.hidden ? null : strip.querySelector('[data-status-key]').dataset.statusKey);
press(); status('maintenance'); sample(); clear(); status('network'); sample(); await release(); sample();
press(); clear(); sample(); await release(); sample();
press(); status('maintenance'); clear(); await release(); sample();
console.log(JSON.stringify(seen)); process.exit(0);
""")
    assert got == [None, None, 'network', 'network', None, None]
