"""Compiled-client and CSS regression tests for shared form controls across four screens:
1. Sign-in Department choice uses the shared searchable picker on desktop and phone (no short-list native fallback).
2. Print or export dialog uses house controls and the shared searchable picker in top-layer <dialog> popovers for
   Preset, What, Range, Page break, Paper, Orientation, and Scale.
3. Insights Exports uses the shared searchable picker for Report breakdown and One person’s duties (Person) while
   keeping the disabled Download .sr-only aria-describedby reason and placeholder intact until a person is picked.
4. Configuration Name and logo uses the house file picker for emblem and wordmark, clean section headings without
   native <fieldset> borders, and a house secondary button for "Use default".
"""
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_TS = ROOT / 'apps/web/src/app.ts'
APP_CSS = ROOT / 'apps/web/public/assets/app.css'
BRANDING_TS = ROOT / 'apps/web/src/branding_settings.ts'


HARNESS = r"""
class FakeEvent {
  constructor(type, init = {}) {
    this.type = type;
    this.bubbles = !!init.bubbles;
    this.cancelable = init.cancelable !== false;
    this.key = init.key || '';
    this.button = init.button ?? 0;
    this.target = init.target || null;
    this.relatedTarget = init.relatedTarget || null;
    this.touches = init.touches || [];
    this.clientX = init.clientX ?? 0;
    this.clientY = init.clientY ?? 0;
    this.defaultPrevented = false;
    this.stopped = false;
    this.ctrlKey = !!init.ctrlKey;
    this.metaKey = !!init.metaKey;
    this.altKey = !!init.altKey;
    this.shiftKey = !!init.shiftKey;
  }
  preventDefault() { this.defaultPrevented = true; }
  stopPropagation() { this.stopped = true; }
  stopImmediatePropagation() { this.stopped = true; }
}
class FakeCustomEvent extends FakeEvent {
  constructor(type, init = {}) { super(type, init); this.detail = init.detail; }
}

class FakeNode {
  static DOCUMENT_POSITION_PRECEDING = 2;
  static DOCUMENT_POSITION_FOLLOWING = 4;
  // The order on the page: a form with several bad fields asks which comes first.
  compareDocumentPosition(other) {
    if (other === this) return 0;
    const path = n => { const way = []; for (; n; n = n.parentNode) way.unshift(n); return way; };
    const mine = path(this), theirs = path(other), at = mine.findIndex((n, i) => n !== theirs[i]);
    if (at === 0) return 1;  // not on the same page
    if (at < 0) return 16 | 4;  // the other is inside this one
    if (!theirs[at]) return 8 | 2;
    const beside = mine[at - 1].childNodes;
    return beside.indexOf(theirs[at]) < beside.indexOf(mine[at]) ? 2 : 4;
  }
  constructor(nodeType = 1) {
    this.nodeType = nodeType;
    this.parentNode = null;
    this.childNodes = [];
  }
  get parentElement() { return this.parentNode instanceof FakeElement ? this.parentNode : null; }
  get isConnected() {
    let cur = this;
    while (cur) {
      if (cur === document.body || cur === document.documentElement) return true;
      cur = cur.parentNode;
    }
    return false;
  }
  contains(other) {
    let cur = other;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parentNode;
    }
    return false;
  }
  getRootNode() {
    let cur = this;
    while (cur.parentNode) cur = cur.parentNode;
    return cur;
  }
  remove() {
    if (!this.parentNode) return;
    const wasFocused = document.activeElement && this.contains(document.activeElement);
    const idx = this.parentNode.childNodes.indexOf(this);
    if (idx >= 0) this.parentNode.childNodes.splice(idx, 1);
    this.parentNode = null;
    if (wasFocused) document.activeElement = document.body;
  }
}

class FakeText extends FakeNode {
  constructor(text) { super(3); this.textContent = String(text); }
}

class ClassList {
  constructor(el) { this.el = el; this.set = new Set(); }
  _sync() { this.el.attrs.set('class', [...this.set].join(' ')); }
  _from(val) { this.set = new Set(String(val || '').split(/\s+/).filter(Boolean)); this._sync(); }
  add(...xs) { for (const x of xs) if (x) this.set.add(x); this._sync(); }
  remove(...xs) { for (const x of xs) this.set.delete(x); this._sync(); }
  toggle(x, on) { const next = on === undefined ? !this.set.has(x) : !!on; next ? this.set.add(x) : this.set.delete(x); this._sync(); return next; }
  contains(x) { return this.set.has(x); }
}

function simpleMatch(el, sel) {
  if (!(el instanceof FakeElement)) return false;
  let rest = sel.trim();
  if (!rest) return false;
  const tagMatch = rest.match(/^([a-zA-Z0-9_-]+)/);
  if (tagMatch) {
    if (el.tagName.toLowerCase() !== tagMatch[1].toLowerCase()) return false;
    rest = rest.slice(tagMatch[1].length);
  }
  const notRe = /:not\(([^)]+)\)/g;
  for (const m of rest.matchAll(notRe)) {
    if (selectorMatches(el, m[1])) return false;
  }
  rest = rest.replace(notRe, '');
  if (rest.includes(':popover-open')) { if (!el._popoverOpen) return false; rest = rest.replace(':popover-open', ''); }
  if (rest.includes(':disabled')) { if (!el.disabled) return false; rest = rest.replace(':disabled', ''); }
  if (rest.includes(':checked')) { if (!el.checked && !el.selected) return false; rest = rest.replace(':checked', ''); }
  for (const m of rest.matchAll(/\.([a-zA-Z0-9_-]+)/g)) if (!el.classList.contains(m[1])) return false;
  rest = rest.replace(/\.[a-zA-Z0-9_-]+/g, '');
  for (const m of rest.matchAll(/#([a-zA-Z0-9_-]+)/g)) if (el.id !== m[1]) return false;
  rest = rest.replace(/#[a-zA-Z0-9_-]+/g, '');
  for (const m of rest.matchAll(/\[([^\]=^$~*]+)(?:([*^$~]?=)(?:"([^"]*)"|([^\]]*)))?\]/g)) {
    const [, name, op, quoted, bare] = m;
    const val = quoted !== undefined ? quoted : bare;
    const got = name === 'hidden' ? (el.hidden ? '' : null) : el.getAttribute(name);
    if (!op) { if (got === null) return false; }
    else if (op === '=') { if (got !== val) return false; }
    else if (op === '^=') { if (got === null || !got.startsWith(val)) return false; }
    else if (op === '*=') { if (got === null || !got.includes(val)) return false; }
    else if (op === '~=') { if (got === null || !got.split(/\s+/).includes(val)) return false; }
  }
  return true;
}

function selectorMatches(el, sel) {
  if (!(el instanceof FakeElement)) return false;
  return sel.split(',').map(s => s.trim()).filter(Boolean).some(part => {
    const clean = part.replace(/^:scope\s*>\s*/, '');
    if (clean.includes('>')) {
      const segs = clean.split(/\s*>\s*/);
      let cur = el;
      for (let i = segs.length - 1; i >= 0; i--) {
        if (!cur || !simpleMatch(cur, segs[i])) return false;
        cur = cur.parentElement;
      }
      return true;
    }
    if (clean.includes(' ')) {
      const segs = clean.split(/\s+/);
      if (!simpleMatch(el, segs.at(-1))) return false;
      let cur = el.parentElement;
      for (let i = segs.length - 2; i >= 0; i--) {
        while (cur && !simpleMatch(cur, segs[i])) cur = cur.parentElement;
        if (!cur) return false;
        cur = cur.parentElement;
      }
      return true;
    }
    return simpleMatch(el, clean);
  });
}

class FakeElement extends FakeNode {
  constructor(tag) {
    super(1);
    this.tagName = String(tag).toUpperCase();
    this.namespaceURI = 'http://www.w3.org/1999/xhtml';
    this.attrs = new Map();
    this.classList = new ClassList(this);
    this.listeners = new Map();
    this._value = '';
    this._hidden = false;
    this._disabled = false;
    this._required = false;
    this._checked = false;
    this._selected = false;
    this._multiple = false;
    this._popoverOpen = false;
    this._customValidity = '';
    this._files = [];
    this.open = false;
    this._rect = {left: 40, top: 80, right: 260, bottom: 118, width: 220, height: 38};
    this.style = {
      map: new Map(),
      setProperty(k, v) { this.map.set(k, String(v)); },
      removeProperty(k) { this.map.delete(k); },
      getPropertyValue(k) { return this.map.get(k) || ''; },
    };
    this.dataset = new Proxy({}, {
      get: (_, prop) => {
        const attr = 'data-' + String(prop).replace(/[A-Z]/g, m => '-' + m.toLowerCase());
        return this.attrs.has(attr) ? this.attrs.get(attr) : undefined;
      },
      set: (_, prop, val) => {
        const attr = 'data-' + String(prop).replace(/[A-Z]/g, m => '-' + m.toLowerCase());
        this.attrs.set(attr, String(val));
        return true;
      },
      deleteProperty: (_, prop) => {
        const attr = 'data-' + String(prop).replace(/[A-Z]/g, m => '-' + m.toLowerCase());
        this.attrs.delete(attr);
        return true;
      },
    });
  }
  get id() { return this.attrs.get('id') || ''; }
  set id(v) { this.setAttribute('id', v); }
  get name() { return this.attrs.get('name') || ''; }
  set name(v) { this.setAttribute('name', v); }
  get type() { return this.attrs.get('type') || (this.tagName === 'BUTTON' ? 'submit' : 'text'); }
  set type(v) { this.setAttribute('type', v); }
  get className() { return this.attrs.get('class') || ''; }
  set className(v) { this.classList._from(v); }
  get hidden() { return this._hidden; }
  set hidden(v) { this._hidden = !!v; if (v) this.attrs.set('hidden', ''); else this.attrs.delete('hidden'); }
  get disabled() { return this._disabled; }
  set disabled(v) { this._disabled = !!v; if (v) this.attrs.set('disabled', ''); else this.attrs.delete('disabled'); }
  get required() { return this._required; }
  set required(v) { this._required = !!v; if (v) this.attrs.set('required', ''); else this.attrs.delete('required'); }
  get checked() { return this._checked; }
  set checked(v) { this._checked = !!v; }
  get selected() { return this._selected; }
  set selected(v) { this._selected = !!v; }
  get multiple() { return this._multiple; }
  set multiple(v) { this._multiple = !!v; if (v) this.attrs.set('multiple', ''); else this.attrs.delete('multiple'); }
  get tabIndex() { return Number(this.attrs.get('tabindex') ?? -1); }
  set tabIndex(v) { this.setAttribute('tabindex', String(v)); }
  get files() { return this._files; }
  set files(v) { this._files = Array.from(v || []); }
  get value() {
    if (this.tagName === 'SELECT') {
      const opts = this.options;
      const sel = opts.find(o => o.selected) || opts[0];
      return sel ? sel.value : this._value;
    }
    return this._value;
  }
  set value(v) {
    this._value = String(v ?? '');
    if (this.tagName === 'OPTION') this.attrs.set('value', this._value);
    if (this.tagName === 'SELECT') {
      for (const o of this.options) o.selected = o.value === this._value;
    }
    if (this.tagName === 'INPUT' && this.type === 'file' && !this._value) {
      this._files = [];
    }
  }
  get options() { return this.querySelectorAll('option'); }
  get selectedOptions() { return this.options.filter(o => o.selected); }
  get control() {
    if (this.tagName !== 'LABEL') return null;
    const f = this.getAttribute('for');
    if (f) return document.getElementById(f);
    return this.querySelector('input,select,textarea');
  }
  get labels() {
    if (!this.id) return [];
    return document.querySelectorAll('label').filter(l => l.getAttribute('for') === this.id);
  }
  get form() { return this.closest('form'); }
  get children() { return this.childNodes.filter(n => n instanceof FakeElement); }
  get firstChild() { return this.childNodes[0] || null; }
  get lastChild() { return this.childNodes.at(-1) || null; }
  get firstElementChild() { return this.children[0] || null; }
  get nextElementSibling() {
    const p = this.parentElement;
    if (!p) return null;
    const kids = p.children;
    const idx = kids.indexOf(this);
    return idx >= 0 && idx + 1 < kids.length ? kids[idx + 1] : null;
  }
  get previousElementSibling() {
    const p = this.parentElement;
    if (!p) return null;
    const kids = p.children;
    const idx = kids.indexOf(this);
    return idx > 0 ? kids[idx - 1] : null;
  }
  get textContent() { return this.childNodes.map(n => n.textContent || '').join(''); }
  set textContent(v) { this.childNodes = v === '' || v == null ? [] : [new FakeText(String(v))]; if (this.childNodes[0]) this.childNodes[0].parentNode = this; }
  get offsetWidth() { return this._rect.width; }
  get offsetHeight() { return this._rect.height; }
  get clientWidth() { return this._rect.width; }
  get clientHeight() { return this._rect.height; }
  get scrollWidth() { return this._rect.width; }
  get offsetParent() { return this.hidden ? null : document.body; }
  getClientRects() { return this.hidden ? [] : [this._rect]; }
  getBoundingClientRect() { return {...this._rect}; }
  setCustomValidity(msg) { this._customValidity = String(msg || ''); }
  get validationMessage() {
    if (this._customValidity) return this._customValidity;
    if (this.required && !this.value) return 'Please fill out this field.';
    return '';
  }
  get validity() {
    const customError = !!this._customValidity;
    const valueMissing = !customError && this.required && !this.value;
    return {valid: !customError && !valueMissing, customError, valueMissing};
  }
  checkValidity() {
    const ok = this.validity.valid;
    if (!ok) this.dispatchEvent(new FakeEvent('invalid', {bubbles: false}));
    return ok;
  }
  reportValidity() { return this.checkValidity(); }
  setAttribute(k, v) {
    const val = String(v);
    if (k === 'class') { this.classList._from(val); return; }
    if (k === 'hidden') this._hidden = true;
    if (k === 'disabled') this._disabled = true;
    if (k === 'required') this._required = true;
    this.attrs.set(k, val);
  }
  getAttribute(k) { return this.attrs.has(k) ? this.attrs.get(k) : null; }
  hasAttribute(k) { return this.attrs.has(k); }
  removeAttribute(k) {
    if (k === 'hidden') this._hidden = false;
    if (k === 'disabled') this._disabled = false;
    if (k === 'required') this._required = false;
    this.attrs.delete(k);
  }
  append(...nodes) {
    for (const n of nodes) {
      if (n == null || n === false) continue;
      const node = n instanceof FakeNode ? n : new FakeText(String(n));
      if (node.parentNode) node.remove();
      node.parentNode = this;
      this.childNodes.push(node);
    }
  }
  prepend(...nodes) {
    for (let i = nodes.length - 1; i >= 0; i--) {
      const n = nodes[i];
      if (n == null || n === false) continue;
      const node = n instanceof FakeNode ? n : new FakeText(String(n));
      if (node.parentNode) node.remove();
      node.parentNode = this;
      this.childNodes.unshift(node);
    }
  }
  insertBefore(node, ref) {
    if (node.parentNode) node.remove();
    node.parentNode = this;
    const idx = ref ? this.childNodes.indexOf(ref) : -1;
    if (idx >= 0) this.childNodes.splice(idx, 0, node);
    else this.childNodes.push(node);
    return node;
  }
  after(...nodes) {
    if (!this.parentNode) return;
    let idx = this.parentNode.childNodes.indexOf(this) + 1;
    for (const n of nodes) {
      if (n == null || n === false) continue;
      const node = n instanceof FakeNode ? n : new FakeText(String(n));
      if (node.parentNode) node.remove();
      node.parentNode = this.parentNode;
      this.parentNode.childNodes.splice(idx++, 0, node);
    }
  }
  replaceChildren(...nodes) {
    for (const c of [...this.childNodes]) c.remove();
    this.append(...nodes);
  }
  replaceWith(...nodes) {
    if (!this.parentNode) return;
    const parent = this.parentNode;
    const idx = parent.childNodes.indexOf(this);
    const inserted = [];
    for (const n of nodes) {
      if (n == null || n === false) continue;
      const node = n instanceof FakeNode ? n : new FakeText(String(n));
      if (node.parentNode) node.remove();
      node.parentNode = parent;
      inserted.push(node);
    }
    parent.childNodes.splice(idx, 1, ...inserted);
    this.parentNode = null;
  }
  cloneNode(deep = false) {
    const copy = new FakeElement(this.tagName);
    for (const [k, v] of this.attrs) copy.setAttribute(k, v);
    if (deep) for (const c of this.childNodes) copy.append(c instanceof FakeElement ? c.cloneNode(true) : new FakeText(c.textContent));
    return copy;
  }
  addEventListener(type, fn, opts) {
    const capture = typeof opts === 'boolean' ? opts : !!opts?.capture;
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push({fn, capture});
  }
  removeEventListener(type, fn, opts) {
    const capture = typeof opts === 'boolean' ? opts : !!opts?.capture;
    const list = this.listeners.get(type);
    if (!list) return;
    this.listeners.set(type, list.filter(x => !(x.fn === fn && x.capture === capture)));
  }
  dispatchEvent(ev) {
    if (!ev.target) ev.target = this;
    const path = [];
    for (let cur = this; cur; cur = cur.parentNode) path.push(cur);
    path.push(document, window);
    for (let i = path.length - 1; i >= 0; i--) {
      for (const h of [...(path[i].listeners?.get(ev.type) || [])]) {
        if (h.capture || path[i] === this) {
          if (h.capture) h.fn.call(path[i], ev);
          if (ev.stopped) return !ev.defaultPrevented;
        }
      }
    }
    for (let i = 0; i < path.length; i++) {
      if (i > 0 && !ev.bubbles) break;
      for (const h of [...(path[i].listeners?.get(ev.type) || [])]) {
        if (!h.capture) {
          h.fn.call(path[i], ev);
          if (ev.stopped) return !ev.defaultPrevented;
        }
      }
    }
    return !ev.defaultPrevented;
  }
  matches(sel) { return selectorMatches(this, sel); }
  closest(sel) {
    for (let cur = this; cur; cur = cur.parentElement) if (cur.matches(sel)) return cur;
    return null;
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = node => {
      for (const c of node.childNodes) {
        if (c instanceof FakeElement) {
          if (c.matches(sel)) out.push(c);
          walk(c);
        }
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  focus() {
    const prev = document.activeElement;
    document.activeElement = this;
    if (prev && prev !== this && prev.dispatchEvent) prev.dispatchEvent(new FakeEvent('focusout', {bubbles: true, relatedTarget: this}));
    this.dispatchEvent(new FakeEvent('focusin', {bubbles: true, relatedTarget: prev}));
    this.dispatchEvent(new FakeEvent('focus', {bubbles: false}));
  }
  click() {
    if (this.tagName === 'INPUT' && this.type === 'file') {
      this._clickedCount = (this._clickedCount || 0) + 1;
      return;
    }
    this.dispatchEvent(new FakeEvent('click', {bubbles: true}));
  }
  scrollIntoView() {}
  getContext() { return null; }
  showPopover() { this._popoverOpen = true; this._popoverShownCount = (this._popoverShownCount || 0) + 1; }
  hidePopover() { this._popoverOpen = false; }
  showModal() { this.open = true; this.setAttribute('open', ''); }
  close() { this.open = false; this.removeAttribute('open'); this.dispatchEvent(new FakeEvent('close', {bubbles: false})); }
}

class HTMLSelectElement extends FakeElement {}
class HTMLOptionElement extends FakeElement {}
class HTMLOptGroupElement extends FakeElement {}
class HTMLInputElement extends FakeElement {}
class HTMLTextAreaElement extends FakeElement {}
class HTMLButtonElement extends FakeElement {}
class HTMLLabelElement extends FakeElement {}
class HTMLDialogElement extends FakeElement {}
class HTMLFormElement extends FakeElement {}

function makeEl(tag) {
  const t = String(tag).toLowerCase();
  if (t === 'select') return new HTMLSelectElement('select');
  if (t === 'option') return new HTMLOptionElement('option');
  if (t === 'optgroup') return new HTMLOptGroupElement('optgroup');
  if (t === 'input') return new HTMLInputElement('input');
  if (t === 'textarea') return new HTMLTextAreaElement('textarea');
  if (t === 'button') return new HTMLButtonElement('button');
  if (t === 'label') return new HTMLLabelElement('label');
  if (t === 'dialog') return new HTMLDialogElement('dialog');
  if (t === 'form') return new HTMLFormElement('form');
  return new FakeElement(tag);
}

const docListeners = new Map();
const winListeners = new Map();
const documentElement = new FakeElement('html');
const body = new FakeElement('body');
documentElement.append(body);

let phoneMatches = false;
let coarseMatches = false;
const matchMediaFn = query => ({
  get matches() {
    if (query.includes('max-width: 720px') || query.includes('max-width:720px')) return phoneMatches;
    if (query.includes('pointer: coarse')) return coarseMatches;
    return false;
  },
  addEventListener() {},
  removeEventListener() {},
});

const document = {
  documentElement,
  body,
  activeElement: body,
  listeners: docListeners,
  createElement: tag => makeEl(tag),
  createElementNS: (_ns, tag) => new FakeElement(tag),
  createTextNode: text => new FakeText(text),
  querySelector: sel => documentElement.querySelector(sel),
  querySelectorAll: sel => documentElement.querySelectorAll(sel),
  getElementById: id => documentElement.querySelectorAll('*').find(n => n.id === id) || null,
  addEventListener(type, fn, opts) {
    const capture = typeof opts === 'boolean' ? opts : !!opts?.capture;
    if (!docListeners.has(type)) docListeners.set(type, []);
    docListeners.get(type).push({fn, capture});
  },
  removeEventListener(type, fn, opts) {
    const capture = typeof opts === 'boolean' ? opts : !!opts?.capture;
    const list = docListeners.get(type);
    if (!list) return;
    docListeners.set(type, list.filter(x => !(x.fn === fn && x.capture === capture)));
  },
};

const windowObj = {
  document,
  innerWidth: 1280,
  innerHeight: 800,
  listeners: winListeners,
  location: {origin: 'http://example.test', href: 'http://example.test/#home', pathname: '/', search: '', hash: '#home'},
  matchMedia: matchMediaFn,
  setTimeout,
  clearTimeout,
  requestAnimationFrame: () => 0,
  cancelAnimationFrame() {},
  addEventListener(type, fn, opts) {
    const capture = typeof opts === 'boolean' ? opts : !!opts?.capture;
    if (!winListeners.has(type)) winListeners.set(type, []);
    winListeners.get(type).push({fn, capture});
  },
  removeEventListener(type, fn, opts) {
    const capture = typeof opts === 'boolean' ? opts : !!opts?.capture;
    const list = winListeners.get(type);
    if (!list) return;
    winListeners.set(type, list.filter(x => !(x.fn === fn && x.capture === capture)));
  },
  dispatchEvent(ev) {
    for (const h of [...(winListeners.get(ev.type) || [])]) h.fn.call(windowObj, ev);
    return !ev.defaultPrevented;
  },
};

const storage = new Map();
globalThis.window = windowObj;
globalThis.document = document;
globalThis.location = windowObj.location;
globalThis.Node = FakeNode;
globalThis.Element = FakeElement;
globalThis.HTMLElement = FakeElement;
globalThis.HTMLSelectElement = HTMLSelectElement;
globalThis.HTMLOptionElement = HTMLOptionElement;
globalThis.HTMLOptGroupElement = HTMLOptGroupElement;
globalThis.HTMLInputElement = HTMLInputElement;
globalThis.HTMLTextAreaElement = HTMLTextAreaElement;
globalThis.HTMLButtonElement = HTMLButtonElement;
globalThis.HTMLLabelElement = HTMLLabelElement;
globalThis.HTMLDialogElement = HTMLDialogElement;
globalThis.HTMLFormElement = HTMLFormElement;
globalThis.Event = FakeEvent;
globalThis.CustomEvent = FakeCustomEvent;
globalThis.KeyboardEvent = FakeEvent;
globalThis.MouseEvent = FakeEvent;
globalThis.PointerEvent = FakeEvent;
globalThis.CSS = {escape: s => String(s).replace(/[^a-zA-Z0-9_-]/g, '\\$&')};
globalThis.getComputedStyle = () => ({getPropertyValue: () => '', overflowX: 'visible', zIndex: '1000', columnGap: '4', fontStyle: 'normal', fontWeight: '400', fontSize: '14px', fontFamily: 'sans-serif', paddingLeft: '8', paddingRight: '28', appearance: 'none'});
globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
globalThis.MutationObserver = class { observe() {} disconnect() {} };
globalThis.matchMedia = matchMediaFn;
globalThis.requestAnimationFrame = windowObj.requestAnimationFrame;
globalThis.cancelAnimationFrame = windowObj.cancelAnimationFrame;
globalThis.localStorage = {
  getItem: k => storage.has(k) ? storage.get(k) : null,
  setItem: (k, v) => storage.set(k, String(v)),
  removeItem: k => storage.delete(k),
  clear: () => storage.clear(),
};
globalThis.innerHeight = 800;
globalThis.innerWidth = 1280;
globalThis.addEventListener = windowObj.addEventListener.bind(windowObj);
globalThis.removeEventListener = windowObj.removeEventListener.bind(windowObj);
globalThis.fetch = async () => ({ok: true, status: 200, headers: new Map(), json: async () => ({views: [], defaults: {}}), text: async () => '{}'});
"""


def run_node(client_modules, script):
    full = (
        HARNESS
        + f"\nconst MODULE_URL = {json.dumps(client_modules.as_uri() + '/')};\n"
        + "const dom = await import(MODULE_URL + 'dom.js');\n"
        + "const picker = await import(MODULE_URL + 'picker.js');\n"
        + script
    )
    res = subprocess.run(
        ['node', '--input-type=module', '-e', full],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert res.returncode == 0, f"node failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    return json.loads(res.stdout)


def test_select_change_without_selected_options_only_adds_a_tip_when_measurable(client_modules):
    out = run_node(client_modules, r"""
const {input, wrap} = dom.select('Group', [
  {value: 'a', label: 'First group'}, {value: 'b', label: 'Second group'},
], 'b');
document.body.append(wrap);
Object.defineProperty(input, 'selectedOptions', {value: undefined});
input.selectedIndex = 1;
const change = () => {
  input.dispatchEvent(new FakeEvent('change', {bubbles: true}));
  return input.title || null;
};
const style = globalThis.getComputedStyle;
delete globalThis.getComputedStyle;
const withoutStyle = change();
globalThis.getComputedStyle = style;
delete FakeElement.prototype.getContext;
const withoutCanvas = change();
FakeElement.prototype.getContext = () => ({measureText: () => ({width: input.clientWidth + 1})});
console.log(JSON.stringify({withoutStyle, withoutCanvas, clipped: change(), value: input.value}));
""")
    assert out == {'withoutStyle': None, 'withoutCanvas': None, 'clipped': 'Second group', 'value': 'b'}


def test_signin_department_choice_uses_shared_searchable_picker_without_phone_exception(client_modules):
    """Screen 1: Department choice uses dom.select() -> shared searchable picker on desktop AND coarse-pointer phone,
    filters by typed text, selects on Enter, toggles via label click, and handles delayed human mouse clicks."""
    out = run_node(client_modules, r"""
phoneMatches = true;
coarseMatches = true;

const dept = dom.select('Department', [
  {value: 'dept-1', label: 'Department Alpha'},
  {value: 'dept-2', label: 'Department Beta'},
  {value: 'dept-3', label: 'Department Gamma'},
]);
const form = dom.el('form', {}, dept.wrap, dom.el('button', {type: 'submit', class: 'button primary'}, 'Continue'));
const wrap = dom.el('div', {class: 'login-form'}, form);
document.body.append(wrap);

const initial = {
  haspopup: dept.input.getAttribute('aria-haspopup'),
  expanded: dept.input.getAttribute('aria-expanded'),
  value: dept.input.value,
};

// Simulate slow human mousedown -> delayed mouseup -> click on coarse-pointer phone with short list (<= 7 options).
dept.input.dispatchEvent(new FakeEvent('mousedown', {bubbles: true, button: 0}));
const afterMousedown = {
  open: !!document.querySelector('.picker'),
  isSheet: !!document.querySelector('.picker.sheet'),
  hasSearch: !!document.querySelector('.picker .picker-search[role=combobox]'),
  expanded: dept.input.getAttribute('aria-expanded'),
  popoverAttr: document.querySelector('.picker')?.getAttribute('popover'),
  popoverShown: document.querySelector('.picker')?._popoverShownCount || 0,
};
dept.input.dispatchEvent(new FakeEvent('mouseup', {bubbles: true, button: 0}));
dept.input.dispatchEvent(new FakeEvent('click', {bubbles: true, button: 0}));
const staysOpenAfterClick = !!document.querySelector('.picker');

// Filter with search box and pick via Enter.
const search = document.querySelector('.picker .picker-search');
search.value = 'beta';
search.dispatchEvent(new FakeEvent('input', {bubbles: true}));
const filteredLabels = document.querySelectorAll('.picker .picker-label').map(n => n.textContent);
search.dispatchEvent(new FakeEvent('keydown', {bubbles: true, key: 'Enter'}));
const afterPick = {
  open: !!document.querySelector('.picker'),
  value: dept.input.value,
  focusedBack: document.activeElement === dept.input,
  expanded: dept.input.getAttribute('aria-expanded'),
};

// Clicking the <label for> opens the shared picker, and Escape closes it returning focus to the field.
await new Promise(r => setTimeout(r, 5));
const label = dept.wrap.querySelector('label');
label.dispatchEvent(new FakeEvent('mousedown', {bubbles: true, button: 0}));
label.dispatchEvent(new FakeEvent('mouseup', {bubbles: true, button: 0}));
label.dispatchEvent(new FakeEvent('click', {bubbles: true, button: 0}));
const openedViaLabel = !!document.querySelector('.picker');
window.dispatchEvent(new FakeEvent('keydown', {bubbles: true, key: 'Escape'}));
const closedViaEscape = {
  open: !!document.querySelector('.picker'),
  focusedBack: document.activeElement === dept.input,
};

console.log(JSON.stringify({initial, afterMousedown, staysOpenAfterClick, filteredLabels, afterPick, openedViaLabel, closedViaEscape}));
""")
    assert out['initial'] == {'haspopup': 'dialog', 'expanded': 'false', 'value': ''}
    assert out['afterMousedown'] == {
        'open': True,
        'isSheet': True,
        'hasSearch': True,
        'expanded': 'true',
        'popoverAttr': 'manual',
        'popoverShown': 1,
    }
    assert out['staysOpenAfterClick'] is True
    assert out['filteredLabels'] == ['Department Beta']
    assert out['afterPick'] == {'open': False, 'value': 'dept-2', 'focusedBack': True, 'expanded': 'false'}
    assert out['openedViaLabel'] is True
    assert out['closedViaEscape'] == {'open': False, 'focusedBack': True}

    # start.ts wires enhanceSelects(), and sign_in.ts uses select('Department', ...) in both signed-out flows.
    assert 'enhanceSelects();' in APP_TS.with_name('start.ts').read_text(encoding='utf-8')
    assert APP_TS.with_name('sign_in.ts').read_text(encoding='utf-8').count("select('Department',") == 2


def test_print_or_export_dialog_uses_shared_controls_and_top_layer_pickers_for_all_seven_choices(client_modules):
    """Screen 2: Print or export dialog uses house controls for Preset and What and top-layer shared searchable
    pickers for Range, Page break, Paper, Orientation, and Scale (and paged What), even on coarse-pointer phones."""
    out = run_node(client_modules, r"""
phoneMatches = true;
coarseMatches = true;

const exp = await import(MODULE_URL + 'schedule_export.js');
const view = dom.el('div', {class: 'panel'}, dom.el('p', {}, 'Sample schedule'));
const host = {
  views: [{id: 'v1', name: 'Doctors'}, {id: 'v2', name: 'Nurses'}],
  days: ['2026-10-05', '2026-10-11'],
  rota: true,
  canShare: false,
  restore() {},
  draw: async () => [{
    title: 'Week',
    period: '5–11 Oct 2026',
    department: 'Synthetic Dept',
    status: 'Published',
    draft: false,
    by: 'Coordinator',
    filters: [],
    view,
  }],
};

exp.exportDialog(host);
const dialog = document.querySelector('dialog.dialog');
const presetBtn = dialog.querySelector('button.export-preset');
const whatBtn = dialog.querySelector('.pick .pick-button');

// Open What (multiPick) and confirm searchable picker opens in top layer inside <dialog>.
whatBtn.click();
const whatPicker = dialog.querySelector('.picker');
const whatInfo = {
  buttonHasPopup: whatBtn.getAttribute('aria-haspopup'),
  open: !!whatPicker,
  hasSearch: !!whatPicker?.querySelector('.picker-search[role=combobox]'),
  popoverAttr: whatPicker?.getAttribute('popover'),
  popoverShown: whatPicker?._popoverShownCount || 0,
};
window.dispatchEvent(new FakeEvent('keydown', {bubbles: true, key: 'Escape'}));

// Test all 5 single-choice <select> controls in Schedule Print or export: Range, Page break, Paper, Orientation, Scale.
const labels = ['Range', 'Page break', 'Paper', 'Orientation', 'Scale'];
const singleResults = {};
for (const labelText of labels) {
  const lbl = dialog.querySelectorAll('label').find(l => l.textContent.trim() === labelText);
  const sel = lbl ? document.getElementById(lbl.getAttribute('for')) : null;
  sel.dispatchEvent(new FakeEvent('click', {bubbles: true}));
  const p = dialog.querySelector('.picker');
  const opts = p ? p.querySelectorAll('.picker-label').map(n => n.textContent) : [];
  singleResults[labelText] = {
    haspopup: sel.getAttribute('aria-haspopup'),
    open: !!p,
    insideDialog: !!p && dialog.contains(p),
    hasSearch: !!p?.querySelector('.picker-search[role=combobox]'),
    popoverAttr: p?.getAttribute('popover'),
    popoverShown: p?._popoverShownCount || 0,
    optionCount: opts.length,
  };
  // Escape closes only the picker, keeping the Print or export dialog open.
  window.dispatchEvent(new FakeEvent('keydown', {bubbles: true, key: 'Escape'}));
  singleResults[labelText].dialogStayedOpen = dialog.open && !dialog.querySelector('.picker');
}

// Verify selecting Paper = A3 via the shared picker updates the value cleanly.
const paperLbl = dialog.querySelectorAll('label').find(l => l.textContent.trim() === 'Paper');
const paperSel = document.getElementById(paperLbl.getAttribute('for'));
paperSel.dispatchEvent(new FakeEvent('click', {bubbles: true}));
const paperSearch = dialog.querySelector('.picker .picker-search');
paperSearch.value = 'a3';
paperSearch.dispatchEvent(new FakeEvent('input', {bubbles: true}));
paperSearch.dispatchEvent(new FakeEvent('keydown', {bubbles: true, key: 'Enter'}));
const paperAfter = paperSel.value;

// Close Schedule export dialog, then open paged mode (where What is a single-choice select) to verify paged What too.
dialog.close();
dialog.remove();

exp.exportDialog({
  ...host,
  paged: {
    formats: [['print', 'PDF'], ['text', 'Plain words']],
    presets: [{id: 'builtin:std', name: 'Standard', print: {format: 'print', view_id: null, range: 'view', paper: 'a4', orientation: 'portrait', scale: 'fit_width', page_break: 'none', margins: 'normal', text_size: 'normal', colour: 'colour', include: [], repeat_headers: true}}],
    includes: [],
    session: {},
    pages: async () => ({summary: '1 page', name: 'rules', text: 'Rules'}),
  },
});
const pagedDialog = document.querySelector('dialog.dialog');
const pagedWhatLbl = pagedDialog.querySelectorAll('label').find(l => l.textContent.trim() === 'What');
const pagedWhatSel = document.getElementById(pagedWhatLbl.getAttribute('for'));
pagedWhatSel.dispatchEvent(new FakeEvent('click', {bubbles: true}));
const pagedWhatPicker = pagedDialog.querySelector('.picker');
const pagedWhatInfo = {
  haspopup: pagedWhatSel.getAttribute('aria-haspopup'),
  open: !!pagedWhatPicker,
  hasSearch: !!pagedWhatPicker?.querySelector('.picker-search[role=combobox]'),
  popoverShown: pagedWhatPicker?._popoverShownCount || 0,
};

console.log(JSON.stringify({
  preset: {
    isButton: presetBtn?.tagName === 'BUTTON',
    hasButtonClass: presetBtn?.classList.contains('button'),
    haspopup: presetBtn?.getAttribute('aria-haspopup'),
  },
  whatInfo,
  singleResults,
  paperAfter,
  pagedWhatInfo,
}));
""")
    assert out['preset'] == {'isButton': True, 'hasButtonClass': True, 'haspopup': 'menu'}
    assert out['whatInfo'] == {'buttonHasPopup': 'dialog', 'open': True, 'hasSearch': True, 'popoverAttr': 'manual', 'popoverShown': 1}
    for label in ('Range', 'Page break', 'Paper', 'Orientation', 'Scale'):
        r = out['singleResults'][label]
        assert r['haspopup'] == 'dialog', (label, r)
        assert r['open'] is True and r['insideDialog'] is True and r['hasSearch'] is True, (label, r)
        assert r['popoverAttr'] == 'manual' and r['popoverShown'] == 1, (label, r)
        assert r['optionCount'] >= 2 and r['dialogStayedOpen'] is True, (label, r)
    assert out['paperAfter'] == 'a3'
    assert out['pagedWhatInfo'] == {'haspopup': 'dialog', 'open': True, 'hasSearch': True, 'popoverShown': 1}


def test_insights_exports_pickers_and_personal_calendar_disabled_reason(client_modules):
    """Screen 3: Report breakdown and One person’s duties (Person) open the shared searchable picker (even on coarse-pointer
    phone with short lists), and One person’s duties keeps its disabled Download .sr-only aria-describedby reason intact."""
    out = run_node(client_modules, r"""
phoneMatches = true;
coarseMatches = true;

const fairness = await import(MODULE_URL + 'fairness.js');
const downloads = [];
const grouping = dom.select('Report breakdown', [
  {value: '', label: 'Whole publication'},
  {value: 'week', label: 'Weekly'},
  {value: 'month', label: 'Monthly'},
], '', false);
const workloadRow = fairness.exportDownloadRow(
  'Hours per person',
  'Duties and hours per person.',
  'scheduled-workload.csv',
  () => '/api/reports/pub-1?format=csv' + (grouping.input.value ? '&grouping=' + grouping.input.value : ''),
  (href, file) => downloads.push({href, file}),
  grouping,
);
const calendarRow = fairness.personalCalendarExportRow({
  full: true,
  base: '/api/reports/pub-1',
  selfPersonId: 'p1',
  people: [
    {value: 'p1', label: 'Staff Alpha'},
    {value: 'p2', label: 'Staff Beta'},
  ],
  onDownload: (href, file) => downloads.push({href, file}),
});
document.body.append(dom.el('ul', {class: 'export-list'}, workloadRow, calendarRow));

const personSel = calendarRow.querySelector('select');
const placeholder = personSel.querySelector('option[value=""]');
const go = calendarRow.querySelectorAll('button').find(b => b.getAttribute('aria-label') === 'Download One person’s duties');
const why = calendarRow.querySelector('.sr-only');

const beforePick = {
  placeholder: placeholder?.textContent,
  value: personSel.value,
  disabled: go.disabled,
  describedBy: go.getAttribute('aria-describedby'),
  whyText: why?.textContent,
  groupingHasPopup: grouping.input.getAttribute('aria-haspopup'),
  personHasPopup: personSel.getAttribute('aria-haspopup'),
};

// Open Report breakdown via shared searchable picker and pick Weekly.
grouping.input.dispatchEvent(new FakeEvent('click', {bubbles: true}));
const gSearch = document.querySelector('.picker .picker-search');
gSearch.value = 'week';
gSearch.dispatchEvent(new FakeEvent('input', {bubbles: true}));
gSearch.dispatchEvent(new FakeEvent('keydown', {bubbles: true, key: 'Enter'}));
const breakdownAfter = grouping.input.value;

// Open Person via shared searchable picker, filter for Beta, pick it, and verify Download unlocks cleanly.
personSel.dispatchEvent(new FakeEvent('click', {bubbles: true}));
const pSearch = document.querySelector('.picker .picker-search');
const personPickerOpen = !!pSearch;
pSearch.value = 'beta';
pSearch.dispatchEvent(new FakeEvent('input', {bubbles: true}));
pSearch.dispatchEvent(new FakeEvent('keydown', {bubbles: true, key: 'Enter'}));
go.click();

const afterPick = {
  personPickerOpen,
  personValue: personSel.value,
  disabled: go.disabled,
  describedBy: go.getAttribute('aria-describedby'),
  whyText: why?.textContent,
  downloads,
};

console.log(JSON.stringify({beforePick, breakdownAfter, afterPick}));
""")
    assert out['beforePick'] == {
        'placeholder': 'Choose a person',
        'value': '',
        'disabled': True,
        'describedBy': 'export-why-one-person-s-duties',
        'whyText': 'Choose a person to download.',
        'groupingHasPopup': 'dialog',
        'personHasPopup': 'dialog',
    }
    assert out['breakdownAfter'] == 'week'
    assert out['afterPick'] == {
        'personPickerOpen': True,
        'personValue': 'p2',
        'disabled': False,
        'describedBy': None,
        'whyText': '',
        'downloads': [{'href': '/api/reports/pub-1?format=ics&person_id=p2', 'file': 'personal-rota.ics'}],
    }

    # Verify app.ts routes Exports through breakdownSelect and personalCalendarExportRow.
    app_src = APP_TS.read_text(encoding='utf-8')
    assert "select('Report breakdown'," in app_src
    assert 'personalCalendarExportRow(' in app_src


def test_refused_insights_download_reaches_the_button_error_handler(client_modules):
    out = run_node(client_modules, r"""
const {exportDownloadRow} = await import(MODULE_URL + 'fairness.js');
const {ApiError} = await import(MODULE_URL + 'api.js');
const refusal = new ApiError('RATE_LIMITED', 'Too many reports or exports', 429);
let asked = 0;
const row = exportDownloadRow('Hours per person', '', 'workload.csv', () => '/api/reports/report',
  async () => { asked++; throw refusal; });
document.body.append(dom.el('div', {id:'toast-tray'}), row);
const go = row.querySelector('button'), press = () => go.listeners.get('click')[0].fn();
press(); press();
const pending = go.getAttribute('aria-busy') === 'true', once = asked;
await new Promise(done => setTimeout(done));
console.log(JSON.stringify({pending, once, busy: go.getAttribute('aria-busy') === 'true', error: document.querySelector('.toast.error')?.textContent}));
process.exit(0);
""")
    assert out['pending'] is True and out['once'] == 1  # a second press never asks for the same file again
    assert out['busy'] is False
    assert 'Too many reports or exports' in out['error']


def test_branding_name_and_logo_uses_house_file_picker_section_headings_and_button(client_modules):
    """Screen 4: Configuration Name and logo uses house file pickers (no raw native file control) in ordinary setting
    rows, 'Use default' as on every row, and zero inline styles."""
    out = run_node(client_modules, r"""
const statusPayload = {
  can_edit: true,
  can_undo: false,
  settings: {
    app_name: 'Sample Rota',
    short_name: 'Sample',
    institution_name: 'Synthetic Hospital',
    emblem_alt: 'Sample emblem',
    wordmark_alt: 'Sample wordmark',
  },
  branding: {
    app_name: 'Sample Rota',
    short_name: 'Sample',
    institution_name: 'Synthetic Hospital',
    emblem_url: '/api/branding/images/custom-emblem',
    wordmark_url: '/api/branding/images/custom-wordmark',
    emblem_alt: 'Sample emblem',
    wordmark_alt: 'Sample wordmark',
    revision: 4,
  },
};
globalThis.fetch = async () => ({
  ok: true,
  status: 200,
  headers: new Map([['content-type', 'application/json']]),
  json: async () => statusPayload,
  text: async () => JSON.stringify(statusPayload),
});

const branding = await import(MODULE_URL + 'branding_settings.js');
const host = {me: () => ({department: {id: 'd1', revision: 1}, organisation: {id: 'o1', revision: 1}}), may: () => true, saved: async () => {}, patched() {}, discard() {}, reload() {}, setLeave() {}, navigate() {}, calendars: () => [], opens: () => false};
const panel = document.createElement('div');
document.body.append(panel);
await branding.brandingSection(panel, host, () => true);

const sections = panel.querySelectorAll('.set-row').filter(r => r.querySelector('.brand-pick'));
const fieldsets = panel.querySelectorAll('fieldset');
const legends = panel.querySelectorAll('legend');

const inspectPick = sec => {
  const heading = sec.querySelector('.set-name');
  const reset = sec.querySelectorAll('button').find(b => b.textContent.trim() === 'Use default');
  const box = sec.querySelector('.file-input-box');
  const nativeInput = box?.querySelector('input.file-input-native');
  const trigger = box?.querySelector('button.file-input-trigger');
  const nameReadout = box?.querySelector('.file-input-name');
  const label = nativeInput ? document.querySelector(`label[for="${nativeInput.id}"]`) : null;
  return {
    labelledBy: sec.querySelector('.brand-pick').getAttribute('aria-labelledby'),
    headingId: heading?.id,
    headingText: heading?.textContent,
    resetClass: reset?.className,
    resetHidden: reset?.parentElement.hidden,
    hasFileBox: !!box,
    inputType: nativeInput?.type,
    inputTabIndex: nativeInput?.tabIndex,
    labelText: label?.textContent,
    triggerClass: trigger?.className,
    triggerText: trigger?.childNodes.filter(n => n.nodeType === 3).map(n => n.textContent).join(''),
    triggerName: trigger?.textContent,
    triggerSuffix: trigger?.querySelector('.sr-only')?.textContent,
    triggerLabelledBy: trigger?.getAttribute('aria-labelledby'),
    triggerAriaLabel: trigger?.getAttribute('aria-label'),
    triggerHasUploadIcon: !!trigger?.querySelector('[data-icon=upload]'),
    initialFileName: nameReadout?.textContent,
    anyInlineStyle: [sec, heading, reset, box, nativeInput, trigger, nameReadout].some(n => n?.hasAttribute?.('style')),
  };
};

const picks = sections.map(inspectPick);

// Clicking the house file button invokes the hidden native file input; picking a file updates the filename readout.
const emblemBox = sections[0].querySelector('.file-input-box');
const emblemInput = emblemBox.querySelector('input.file-input-native');
const emblemTrigger = emblemBox.querySelector('button.file-input-trigger');
const emblemName = emblemBox.querySelector('.file-input-name');
emblemTrigger.click();
const triggerClickedInput = emblemInput._clickedCount || 0;

// Trigger an invalid file error via watchErrors and verify aria-invalid & aria-describedby mirror to the house button.
emblemInput.files = [{name: 'bad.svg', type: 'image/svg+xml', size: 12}];
emblemInput.dispatchEvent(new FakeEvent('change', {bubbles: true}));
const afterInvalid = {
  fileName: emblemName.textContent,
  inputInvalid: emblemInput.getAttribute('aria-invalid'),
  triggerInvalid: emblemTrigger.getAttribute('aria-invalid'),
  triggerDescribedBy: emblemTrigger.getAttribute('aria-describedby'),
  errorVisible: !sections[0].querySelector('.field-error[data-auto]')?.hidden,
};

// "Use default" clears the file, resets its readout to "No file chosen", clears the error and goes.
const emblemReset = sections[0].querySelectorAll('button').find(b => b.textContent.trim() === 'Use default');
emblemReset.click();
const afterReset = {
  fileName: emblemName.textContent,
  inputInvalid: emblemInput.getAttribute('aria-invalid'),
  triggerInvalid: emblemTrigger.getAttribute('aria-invalid'),
  resetHidden: emblemReset.parentElement.hidden,
};

console.log(JSON.stringify({
  fieldsetCount: fieldsets.length,
  legendCount: legends.length,
  picks,
  triggerClickedInput,
  afterInvalid,
  afterReset,
}));
""")
    assert out['fieldsetCount'] == 0
    assert out['legendCount'] == 0
    assert len(out['picks']) == 2
    for pick, expected_title, expected_label in zip(
        out['picks'],
        ['Emblem', 'Wordmark'],
        ['Emblem image', 'Wordmark image'],
    ):
        assert pick['labelledBy'] == pick['headingId'] and pick['headingText'] == expected_title
        assert 'link-button' in pick['resetClass'].split()
        assert pick['resetHidden'] is False
        assert pick['hasFileBox'] is True
        assert pick['inputType'] == 'file' and pick['inputTabIndex'] == -1
        assert pick['labelText'] == expected_label
        assert 'button' in pick['triggerClass'].split() and 'secondary' in pick['triggerClass'].split()
        assert pick['triggerText'] == 'Choose file'
        assert pick['triggerName'] == f'Choose file: {expected_label}'
        assert pick['triggerSuffix'] == f': {expected_label}'
        assert pick['triggerAriaLabel'] is None and pick['triggerLabelledBy'] is None
        assert pick['triggerHasUploadIcon'] is True
        assert pick['initialFileName'] == 'No file chosen'
        assert pick['anyInlineStyle'] is False

    assert out['triggerClickedInput'] == 1
    assert out['afterInvalid']['fileName'] == 'bad.svg'
    assert out['afterInvalid']['inputInvalid'] == 'true'
    assert out['afterInvalid']['triggerInvalid'] == 'true'
    assert out['afterInvalid']['triggerDescribedBy']
    assert out['afterInvalid']['errorVisible'] is True
    assert out['afterReset'] == {
        'fileName': 'No file chosen',
        'inputInvalid': None,
        'triggerInvalid': None,
        'resetHidden': True,
    }


def test_app_css_styles_house_file_picker_and_branding_sections_cleanly():
    css = APP_CSS.read_text(encoding='utf-8')
    assert '.file-input-box{' in css
    assert '.field .file-input-native{' in css
    native_rule = re.search(r'\.field \.file-input-native\{([^}]*)\}', css)
    assert native_rule, 'missing .field .file-input-native rule'
    assert 'clip-path:inset(50%)' in native_rule.group(1)
    assert 'display:none' not in native_rule.group(1)
    assert '.file-input-box:has(.file-input-native[aria-invalid=true])' in css
    assert '.file-input-native)' in css  # excluded from the phone 44 px input target rule
    assert '.set-control.brand-pick{' in css
    # Name and logo is ordinary setting rows: no <fieldset>, and no button of its own for Use default.
    src = BRANDING_TS.read_text(encoding='utf-8')
    assert "el('fieldset'" not in src
    assert "button('Use default'" not in src
