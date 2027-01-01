"""Deterministic layout guards for legend fitting and toast stacking."""
import json
import subprocess

from .test_client_toast_save import FAKE_DOM


def run_node(script: str):
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def test_unchanged_legend_does_not_repeat_layout_and_width_or_keys_refit(client_modules):
    uri = (client_modules / 'dom.js').as_uri()
    out = run_node(
        FAKE_DOM
        + r'''let frames = [];
globalThis.requestAnimationFrame = fn => { frames.push(fn); return frames.length; };
globalThis.CSS = {escape: s => s};
globalThis.ResizeObserver = class {
  constructor(cb) { this.cb = cb; globalThis.legendResize = this; }
  observe() {}
  unobserve() {}
  disconnect() {}
};
'''
        + f"const d = await import({json.dumps(uri)});"
        + r'''
const key = d.legend('Key');
const host = d.el('div', {}, key.root);
document.body.append(host);
let reads = 0;
Object.defineProperty(key.root, 'clientWidth', {configurable: true, get: () => 200});
Object.defineProperty(key.root, 'scrollWidth', {get: () => { reads++; return 200; }});
key.mark(d.el('span'), 'one', 'swatch', 'One');
key.mark(d.el('span'), 'two', 'swatch', 'Two');
await Promise.resolve();
const afterPaint = reads;
d.buildingPage(host);
d.buildingPage(null);
const afterMount = reads;
d.buildingPage(host);
d.buildingPage(null);
const afterUnchanged = reads;
key.mark(d.el('span'), 'three', 'swatch', 'Three');
await Promise.resolve();
const afterKeyChange = reads;
Object.defineProperty(key.root, 'clientWidth', {configurable: true, get: () => 160});
legendResize.cb([{target: key.root, contentRect: {width: 160, height: 10}}]);
for (const frame of frames.splice(0)) frame();
const afterResize = reads;
console.log(JSON.stringify({afterPaint, afterMount, afterUnchanged, afterKeyChange, afterResize}));
''',
    )
    assert out['afterPaint'] > 0
    assert out['afterMount'] == out['afterPaint']
    assert out['afterUnchanged'] == out['afterMount']
    assert out['afterKeyChange'] > out['afterUnchanged']
    assert out['afterResize'] > out['afterKeyChange']


def test_rapid_notifications_stack_once_per_animation_frame(client_modules):
    uri = (client_modules / 'dom.js').as_uri()
    out = run_node(
        FAKE_DOM
        + r'''globalThis.window = globalThis;
globalThis.addEventListener = () => {};
globalThis.removeEventListener = () => {};
'''
        + f"const d = await import({json.dumps(uri)});"
        + r'''
let frames = [];
globalThis.requestAnimationFrame = fn => { frames.push(fn); return frames.length; };
let trayReads = 0;
const originalRect = HTMLElement.prototype.getBoundingClientRect;
HTMLElement.prototype.getBoundingClientRect = function() {
  if (this.id === 'toast-tray') trayReads++;
  return originalRect.call(this);
};
const done = [d.notify('One', 'info'), d.notify('Two', 'info'), d.notify('Three', 'info')];
const before = trayReads;
for (const frame of frames.splice(0)) frame();
const after = trayReads;
console.log(JSON.stringify({frames: frames.length, readsBefore: before, readsAfter: after,
  text: document.querySelector('#toast-tray').textContent}));
for (const close of done) close(false);
''',
    )
    assert out['frames'] == 0
    assert out['readsBefore'] == 0
    assert out['readsAfter'] == 1
    assert out['text'].startswith('Three')


LEGEND_DOM_SHIM = FAKE_DOM + r'''
Node.TEXT_NODE = 3;
let frames = [];
globalThis.requestAnimationFrame = fn => { frames.push(fn); return frames.length; };
globalThis.cancelAnimationFrame = () => {};
globalThis.CSS = {escape: s => s};
const winTarget = new EventTarget();
globalThis.window = globalThis;
globalThis.addEventListener = winTarget.addEventListener.bind(winTarget);
globalThis.removeEventListener = winTarget.removeEventListener.bind(winTarget);
globalThis.dispatchEvent = winTarget.dispatchEvent.bind(winTarget);
document.documentElement = {clientWidth: 1440, style: {setProperty(){}, removeProperty(){}, getPropertyValue: () => ''}};
const origSetAttr = N.prototype.setAttribute;
N.prototype.setAttribute = function(k, v) {
  origSetAttr.call(this, k, v);
  if (k.startsWith('data-')) this.dataset[k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = String(v);
};
N.prototype.cloneNode = function(deep) {
  const c = new N(this.tagName === '#TEXT' ? '#text' : this.tagName.toLowerCase(), this._t);
  c.attrs = {...this.attrs};
  c.dataset = {...this.dataset};
  c.hidden = this.hidden;
  c._markGen = this._markGen;
  if (deep) for (const k of this.kids) c.append(k.cloneNode(true));
  return c;
};
Object.defineProperty(N.prototype, 'offsetWidth', {configurable: true, get() { return 180; }});
Object.defineProperty(N.prototype, 'offsetHeight', {configurable: true, get() { return 120; }});
N.prototype.getBoundingClientRect = function() {
  return {top: 10, left: 10, right: 90, bottom: 34, width: 80, height: 24};
};
N.prototype.getClientRects = function() { return [this.getBoundingClientRect()]; };
globalThis.getComputedStyle = () => ({overflowX: 'visible', overflowY: 'visible', position: 'static', display: 'block', getPropertyValue: () => ''});
globalThis.ResizeObserver = class {
  constructor(cb) { this.cb = cb; globalThis.legendResize = this; }
  observe() {}
  unobserve() {}
  disconnect() {}
};
globalThis.MutationObserver = class {
  constructor(cb) { this.cb = cb; (globalThis.mutationObservers ??= []).push(this); }
  observe() {}
  disconnect() {}
};
'''


def test_follow_skips_unrelated_changes_but_refits_and_rebuilds_for_marks(client_modules):
    uri = (client_modules / 'dom.js').as_uri()
    out = run_node(
        LEGEND_DOM_SHIM
        + f"const d = await import({json.dumps(uri)});"
        + r'''
const key = d.legend(), view = d.el('div'), section = d.el('div'), detail = d.el('div');
const a = key.mark(d.el('span'), 'a', 'red', 'A'), b = key.mark(d.el('span'), 'b', 'blue', 'B');
key.mark(a, 'c', 'green', 'C');
section.append(a, b);
view.append(section, detail);
let scans = 0, width = 200;
const query = view.querySelectorAll.bind(view);
view.querySelectorAll = s => { if (s === '[data-lg]') scans++; return query(s); };
Object.defineProperty(key.root, 'clientWidth', {get: () => width});
const holder = d.el('div', {}, key.root);
document.body.append(holder);
key.follow([view]);
const sync = mutationObservers.at(-1).cb;
const text = {type: 'childList', addedNodes: [{nodeType: 3}], removedNodes: [{nodeType: 3}]};
const hidden = target => ({type: 'attributes', attributeName: 'hidden', target});
const entries = () => key.root.children.map(li => li.dataset.lgK).join('');
const states = [entries()];
const change = (...records) => { sync(records); states.push(entries()); };
width = 160;
detail.hidden = true;
change(text, hidden(detail));
change(text);
const stable = {scans, width: key.root.dataset.lgWidth};
// Visibility can change outside the observed subtree, including between follow and mount.
holder.hidden = true;
holder.append(view);
change(text);
holder.hidden = false;
change(text);
a.hidden = true;
change(hidden(a));
a.hidden = false;
change(text, hidden(a));
section.hidden = true;
change(hidden(section));
section.hidden = false;
section.prepend(b);
change(text, {type: 'childList', addedNodes: [b], removedNodes: [b]}, hidden(section));
section.replaceChildren(a);
change(text, {type: 'childList', addedNodes: [], removedNodes: [b]});
const stamp = a.getAttribute('data-lg');
a.removeAttribute('data-lg');
sync([{type: 'attributes', attributeName: 'data-lg', target: a}]);
change(text);
a.setAttribute('data-lg', stamp);
change({type: 'attributes', attributeName: 'data-lg', target: a}, text);
// A bulk filter should take one full pass without querying each changed subtree.
let probes = 0;
const prior = scans;
for (const node of [detail, section]) {
  const find = node.querySelector.bind(node);
  node.querySelector = s => { probes++; return find(s); };
}
detail.hidden = false;
section.hidden = true;
change(hidden(detail), text, hidden(section));
console.log(JSON.stringify({stable, states, bulk: [scans - prior, probes]}));
''',
    )
    assert out['states'] == ['acb', 'acb', 'acb', '', 'acb', 'b', 'acb', '', 'bac', 'ac', '', 'ac', '']
    assert out['bulk'] == [1, 0]
    assert out['stable'] == {'scans': 1, 'width': '160'}


def test_follow_reconciles_manual_edits_other_views_and_custom_visibility(client_modules):
    uri = (client_modules / 'dom.js').as_uri()
    out = run_node(
        LEGEND_DOM_SHIM
        + f"const d = await import({json.dumps(uri)});"
        + r'''
const key = d.legend(), view = d.el('div'), other = d.el('div'), mark = d.el('span');
const events = [], action = name => ({act: () => events.push(name)});
view.append(key.mark(mark, 'a', 'red', 'A', 1, action('first')));
document.body.append(view, other, key.root);
key.follow([view]);
const text = [{type: 'childList', addedNodes: [{nodeType: 3}], removedNodes: []}];
const sync = mutationObservers.at(-1).cb, states = [];
for (const edit of [
  () => key.mark(mark, 'a', 'red', 'New A', 1, action('current')),
  () => key.mark(d.el('span'), 'a', 'red', 'Detached', 1, action('detached')),
  () => key.laidOut('virtual', 'blue', 'Virtual'),
  () => key.tag('lead'),
  () => key.clear(),
  () => key.follow([other]),
]) {
  edit();
  await Promise.resolve();
  sync(text);
  states.push(key.root.textContent);
  key.root.querySelector('button')?.click();
}
key.follow([view], n => n.textContent === 'shown');
const custom = mutationObservers.at(-1).cb;
const visibility = [key.root.hidden];
for (const word of ['shown', 'gone']) {
  mark.textContent = word;
  custom(text);
  visibility.push(key.root.hidden);
}
console.log(JSON.stringify({events, states, visibility}));
''',
    )
    assert out['states'] == ['New A'] * 6
    assert out['events'] == ['current'] * 6
    assert out['visibility'] == [True, False, True]


def test_unchanged_overflow_redraw_keeps_dom_popover_and_refreshes_live_handlers_and_marks(client_modules):
    uri = (client_modules / 'dom.js').as_uri()
    out = run_node(
        LEGEND_DOM_SHIM
        + f"const d = await import({json.dumps(uri)});"
        + r'''
const view = d.el('div');
const key = d.legend('Key');
const host = d.el('div', {}, view, key.root);
document.body.append(host);
const moreButton = () => key.root.querySelector(':scope>.lg-more')?.querySelector('button') ?? null;

let reads = 0;
Object.defineProperty(key.root, 'clientWidth', {configurable: true, get: () => 120});
Object.defineProperty(key.root, 'scrollWidth', {
  configurable: true,
  get() {
    reads++;
    const visibleEntries = this.children.filter(c => c.hasAttribute('data-lg-entry') && !c.hidden).length;
    const hasMore = this.children.some(c => c.classList.contains('lg-more')) ? 25 : 0;
    return visibleEntries * 45 + hasMore;
  },
});

const events = [];
const defs = [['one', 'One'], ['two', 'Two'], ['three', 'Three'], ['four', 'Four']];
const populate = (gen) => {
  const nodes = defs.map(([k, label]) => {
    const target = {gen, key: k};
    const sw = d.el('span', {class: 'lg-swatch swatch-' + k, 'aria-hidden': 'true'});
    sw._markGen = gen;
    const node = d.el('span');
    key.mark(node, k, sw, label, 1, {
      hover: on => events.push(`${target.gen}:${target.key}:hover:${on}`),
      act: () => events.push(`${target.gen}:${target.key}:act`),
      aria: `Filter ${label}`,
    });
    return node;
  });
  view.replaceChildren(...nodes);
};

populate('v1');
key.follow([view]);
const observer = globalThis.mutationObservers.at(-1);

const initialLis = key.root.querySelectorAll(':scope>li[data-lg-entry]');
const initialHidden = initialLis.map(li => li.hidden);
const initialMore = moreButton();
const initialMoreText = initialMore.textContent;
const readsAfterInitial = reads;

// Open the "+2" popover and verify v1 handlers fire before redraw.
initialMore.click();
const panel = document.querySelector('.popover');
const panelOpenBefore = !!panel?.isConnected;
const popButtons = p => p.querySelectorAll('.lg-pop').map(x => x.querySelector('button'));
initialLis[0].querySelector('button').dispatchEvent(new Event('mouseenter'));
initialLis[0].querySelector('button').click();
popButtons(panel)[2].dispatchEvent(new Event('mouseenter'));
popButtons(panel)[2].click();
const eventsV1 = events.splice(0);

// Redraw via follow() with the exact same entries, but NEW mark objects and NEW use handlers.
const readsBeforeFollow = reads;
populate('v2');
observer.cb();
await Promise.resolve();

const afterFollowLis = key.root.querySelectorAll(':scope>li[data-lg-entry]');
const afterFollowMore = moreButton();
const readsAfterFollow = reads;
const sameDomAfterFollow = initialLis.length === afterFollowLis.length
  && initialLis.every((li, i) => li === afterFollowLis[i])
  && initialMore === afterFollowMore;
const hiddenAfterFollow = afterFollowLis.map(li => li.hidden);
const moreTextAfterFollow = afterFollowMore?.textContent ?? null;
const panelOpenAfterFollow = !!panel?.isConnected;

// Hover and click on BOTH the kept <li> AND the already-open "+2" popover must invoke v2 (never v1).
afterFollowLis[0].querySelector('button').dispatchEvent(new Event('mouseenter'));
afterFollowLis[0].querySelector('button').dispatchEvent(new Event('mouseleave'));
afterFollowLis[0].querySelector('button').click();
popButtons(panel)[2].dispatchEvent(new Event('mouseenter'));
popButtons(panel)[2].click();
const eventsV2 = events.splice(0);

// Closing and reopening "+2" must clone the new v2 mark objects too.
afterFollowMore.click();
afterFollowMore.click();
const reopenedPanel = document.querySelector('.popover');
const reopenedMarkGens = popButtons(reopenedPanel).map(b => b.firstChild._markGen);

// Redraw via clear() + mark() + microtask with v3 handlers/marks also keeps DOM and open popover intact.
const readsBeforeClearSame = reads;
key.clear();
populate('v3');
await Promise.resolve();
const readsAfterClearSame = reads;
const panelOpenAfterClearSame = !!reopenedPanel?.isConnected;
const sameMoreAfterClearSame = moreButton() === initialMore;
afterFollowLis[1].querySelector('button').click();
popButtons(reopenedPanel)[3].click();
const eventsV3 = events.splice(0);

// queued must have reset cleanly: adding a 5th entry via mark() triggers a full repaint + refit.
key.mark(d.el('span'), 'five', d.el('span', {class: 'lg-swatch swatch-five', 'aria-hidden': 'true'}), 'Five', 1);
await Promise.resolve();
const readsAfterFifth = reads;
const afterFifthCount = key.root.querySelectorAll(':scope>li[data-lg-entry]').length;
const afterFifthHidden = key.root.querySelectorAll(':scope>li[data-lg-entry]').map(li => li.hidden);
const afterFifthMore = moreButton()?.textContent ?? null;

console.log(JSON.stringify({
  initialHidden, initialMoreText, panelOpenBefore, eventsV1,
  readsAfterInitial, readsBeforeFollow, readsAfterFollow, sameDomAfterFollow, hiddenAfterFollow, moreTextAfterFollow,
  panelOpenAfterFollow, eventsV2, reopenedMarkGens,
  readsBeforeClearSame, readsAfterClearSame, panelOpenAfterClearSame, sameMoreAfterClearSame, eventsV3,
  readsAfterFifth, afterFifthCount, afterFifthHidden, afterFifthMore,
}));
''',
    )
    assert out['initialHidden'] == [False, False, True, True]
    assert out['initialMoreText'] == '+2'
    assert out['panelOpenBefore'] is True
    assert out['eventsV1'] == ['v1:one:hover:true', 'v1:one:act', 'v1:three:hover:true', 'v1:three:act']

    assert out['readsAfterFollow'] == out['readsBeforeFollow']
    assert out['sameDomAfterFollow'] is True
    assert out['hiddenAfterFollow'] == [False, False, True, True]
    assert out['moreTextAfterFollow'] == '+2'
    assert out['panelOpenAfterFollow'] is True
    assert out['eventsV2'] == [
        'v2:one:hover:true', 'v2:one:hover:false', 'v2:one:act',
        'v2:three:hover:true', 'v2:three:act',
    ]
    assert out['reopenedMarkGens'] == ['v2', 'v2', 'v2', 'v2']

    assert out['readsAfterClearSame'] == out['readsBeforeClearSame']
    assert out['panelOpenAfterClearSame'] is True
    assert out['sameMoreAfterClearSame'] is True
    assert out['eventsV3'] == ['v3:two:act', 'v3:four:act']

    assert out['readsAfterFifth'] > out['readsAfterClearSame']
    assert out['afterFifthCount'] == 5
    assert out['afterFifthHidden'] == [False, False, True, True, True]
    assert out['afterFifthMore'] == '+3'


def test_legend_invalidates_on_changed_entry_hidden_to_shown_print_and_font_load(client_modules):
    uri = (client_modules / 'dom.js').as_uri()
    out = run_node(
        LEGEND_DOM_SHIM
        + r'''
let printMatches = false;
const printTarget = new EventTarget();
const printMql = {
  get matches() { return printMatches; },
  addEventListener: printTarget.addEventListener.bind(printTarget),
  removeEventListener: printTarget.removeEventListener.bind(printTarget),
};
globalThis.matchMedia = q => q === 'print' ? printMql : {matches: false, addEventListener(){}, removeEventListener(){}};

let resolveFontsReady;
const fontsTarget = new EventTarget();
document.fonts = {
  ready: new Promise(r => { resolveFontsReady = r; }),
  addEventListener: fontsTarget.addEventListener.bind(fontsTarget),
  removeEventListener: fontsTarget.removeEventListener.bind(fontsTarget),
};
'''
        + f"const d = await import({json.dumps(uri)});"
        + r'''
const key = d.legend('Key');
const host = d.el('div', {}, key.root);
document.body.append(host);
const moreButton = () => key.root.querySelector(':scope>.lg-more')?.querySelector('button') ?? null;

let currentWidth = 120;
let reads = 0;
Object.defineProperty(key.root, 'clientWidth', {configurable: true, get: () => currentWidth});
Object.defineProperty(key.root, 'scrollWidth', {
  configurable: true,
  get() {
    reads++;
    const visibleEntries = this.children.filter(c => c.hasAttribute('data-lg-entry') && !c.hidden).length;
    const hasMore = this.children.some(c => c.classList.contains('lg-more')) ? 25 : 0;
    return visibleEntries * 45 + hasMore;
  },
});

key.mark(d.el('span'), 'one', 'swatch', 'One');
key.mark(d.el('span'), 'two', 'swatch', 'Two');
key.mark(d.el('span'), 'three', 'swatch', 'Three');
await Promise.resolve();
const afterInitial = reads;

// 1. Changed entry triggers repaint + refit.
key.mark(d.el('span'), 'four', 'swatch', 'Four');
await Promise.resolve();
const afterEntryChange = reads;
const moreAfterChange = moreButton()?.textContent ?? null;

// 2. Hidden (clientWidth === 0) then shown again triggers refit.
currentWidth = 0;
legendResize.cb([{target: key.root, contentRect: {width: 0, height: 0}}]);
for (const frame of frames.splice(0)) frame();
const widthWhileHidden = key.root.dataset.lgWidth;
const readsWhileHidden = reads;
currentWidth = 120;
legendResize.cb([{target: key.root, contentRect: {width: 120, height: 24}}]);
for (const frame of frames.splice(0)) frame();
const afterShownAgain = reads;
const widthAfterShown = key.root.dataset.lgWidth;
const moreAfterShown = moreButton()?.textContent ?? null;

// 3. Print (beforeprint and print media change) triggers refit.
window.dispatchEvent(new Event('beforeprint'));
const afterBeforePrint = reads;
printMatches = true;
printTarget.dispatchEvent(new Event('change'));
const afterPrintMedia = reads;
printMatches = false;
window.dispatchEvent(new Event('afterprint'));
const afterAfterPrint = reads;

// 4. Fonts finishing load (document.fonts.ready and loadingdone) trigger refit.
resolveFontsReady();
await Promise.resolve();
await Promise.resolve();
const afterFontsReady = reads;
fontsTarget.dispatchEvent(new Event('loadingdone'));
const afterLoadingDone = reads;

console.log(JSON.stringify({
  afterInitial, afterEntryChange, moreAfterChange,
  widthWhileHidden, readsWhileHidden, afterShownAgain, widthAfterShown, moreAfterShown,
  afterBeforePrint, afterPrintMedia, afterAfterPrint,
  afterFontsReady, afterLoadingDone,
}));
''',
    )
    assert out['afterInitial'] > 0
    assert out['afterEntryChange'] > out['afterInitial']
    assert out['moreAfterChange'] == '+2'

    assert out['widthWhileHidden'] == '0'
    assert out['readsWhileHidden'] == out['afterEntryChange']
    assert out['afterShownAgain'] > out['readsWhileHidden']
    assert out['widthAfterShown'] == '120'
    assert out['moreAfterShown'] == '+2'

    assert out['afterBeforePrint'] > out['afterShownAgain']
    assert out['afterPrintMedia'] > out['afterBeforePrint']
    assert out['afterAfterPrint'] > out['afterPrintMedia']

    assert out['afterFontsReady'] > out['afterAfterPrint']
    assert out['afterLoadingDone'] > out['afterFontsReady']


def test_follow_layout_scroll_restacks_and_cleans_up_scroll_listener(client_modules):
    uri = (client_modules / 'dom.js').as_uri()
    out = run_node(
        LEGEND_DOM_SHIM
        + r'''
const docTarget = new EventTarget();
const docListeners = [];
document.addEventListener = (type, fn, opts) => {
  docListeners.push(['add', type, typeof opts === 'object' ? !!opts.capture : !!opts]);
  docTarget.addEventListener(type, fn, opts);
};
document.removeEventListener = (type, fn, opts) => {
  docListeners.push(['remove', type, typeof opts === 'object' ? !!opts.capture : !!opts]);
  docTarget.removeEventListener(type, fn, opts);
};
'''
        + f"const d = await import({json.dumps(uri)});"
        + r'''
let trayReads = 0;
const originalRect = HTMLElement.prototype.getBoundingClientRect;
HTMLElement.prototype.getBoundingClientRect = function() {
  if (this.id === 'toast-tray') trayReads++;
  return originalRect.call(this);
};
const close = d.notify('One', 'info');
for (const frame of frames.splice(0)) frame();
const afterShow = trayReads;
const layoutObserver = globalThis.mutationObservers.at(-1);
const tray = document.querySelector('#toast-tray');

// Tray style mutations are skipped.
layoutObserver.cb([{type: 'attributes', target: tray, attributeName: 'style'}]);
for (const frame of frames.splice(0)) frame();
const afterTrayStyle = trayReads;

// Scroll events are NOT skipped and schedule a restack.
docTarget.dispatchEvent(new Event('scroll'));
for (const frame of frames.splice(0)) frame();
const afterScroll = trayReads;

// Closing the last toast removes the capture-phase scroll listener and stops restacking on scroll.
close(false);
layoutObserver.cb([{type: 'childList', target: tray}]);
for (const frame of frames.splice(0)) frame();
const beforePostCloseScroll = trayReads;
docTarget.dispatchEvent(new Event('scroll'));
for (const frame of frames.splice(0)) frame();
const afterPostCloseScroll = trayReads;

console.log(JSON.stringify({
  afterShow, afterTrayStyle, afterScroll,
  beforePostCloseScroll, afterPostCloseScroll,
  scrollEvents: docListeners.filter(([, type]) => type === 'scroll'),
}));
''',
    )
    assert out['afterShow'] == 1
    assert out['afterTrayStyle'] == 1
    assert out['afterScroll'] == 2
    assert out['afterPostCloseScroll'] == out['beforePostCloseScroll']
    assert ['add', 'scroll', True] in out['scrollEvents']
    assert ['remove', 'scroll', True] in out['scrollEvents']
