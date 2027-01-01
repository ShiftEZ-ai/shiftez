"""Compiled-client tests proving every unavailable Rules selection checkbox exposes an accessible reason through the
shared disabledWhy helper (aria-describedby target text + sr-only .why-unavailable + data-tip on the input and
.dt-check-hit target), while enabled checkboxes carry neither disabled nor any disabled reason."""
import json
import subprocess
from pathlib import Path

from .test_client_menu_keep import SELECTORS
from .test_client_reach_list_repaint import CLONE
from .test_client_toast_save import FAKE_DOM

ROOT = Path(__file__).resolve().parents[1]
RULES_TREE_PATH = ROOT / 'apps/web/src/rules_tree.ts'

PREAMBLE = FAKE_DOM + SELECTORS + CLONE + r"""
// Sync dataset <-> data-* attributes like a real browser DOM so both dataset.tip and getAttribute('data-tip') match.
const origSetAttr = N.prototype.setAttribute;
const origRemAttr = N.prototype.removeAttribute;
const camelToKebab = k => 'data-' + k.replace(/[A-Z]/g, m => '-' + m.toLowerCase());
const kebabToCamel = k => k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
function attachDataset(node) {
  node.dataset = new Proxy({}, {
    get(_, prop) {
      if (typeof prop !== 'string') return undefined;
      const v = node.attrs[camelToKebab(prop)];
      return v === undefined ? undefined : v;
    },
    set(_, prop, val) {
      if (typeof prop === 'string') node.attrs[camelToKebab(prop)] = String(val);
      return true;
    },
    deleteProperty(_, prop) {
      if (typeof prop === 'string') delete node.attrs[camelToKebab(prop)];
      return true;
    },
    has(_, prop) {
      return typeof prop === 'string' && camelToKebab(prop) in node.attrs;
    },
    ownKeys() {
      return Object.keys(node.attrs).filter(k => k.startsWith('data-')).map(kebabToCamel);
    },
    getOwnPropertyDescriptor(_, prop) {
      if (typeof prop !== 'string') return undefined;
      const k = camelToKebab(prop);
      return k in node.attrs ? { enumerable: true, configurable: true, value: node.attrs[k] } : undefined;
    },
  });
}
N.prototype.setAttribute = function(k, v) { return origSetAttr.call(this, k, v); };
N.prototype.removeAttribute = function(k) { return origRemAttr.call(this, k); };
const origCreate = document.createElement;
document.createElement = tag => { const n = origCreate(tag); attachDataset(n); return n; };
const origCreateNS = document.createElementNS;
document.createElementNS = (ns, tag) => { const n = origCreateNS(ns, tag); attachDataset(n); return n; };
attachDataset(body);
document.getElementById = id => body.all().find(n => n.id === id) || null;
globalThis.window = globalThis;
const winEvents = new EventTarget();
window.addEventListener = winEvents.addEventListener.bind(winEvents);
window.removeEventListener = winEvents.removeEventListener.bind(winEvents);
window.dispatchEvent = winEvents.dispatchEvent.bind(winEvents);
globalThis.Element = N;
globalThis.HTMLButtonElement = N;
globalThis.HTMLInputElement = N;
globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
globalThis.getComputedStyle = () => ({ getPropertyValue: () => '' });
globalThis.CSS = { escape: s => String(s) };
const store = new Map();
globalThis.localStorage = {
  getItem: k => store.has(k) ? store.get(k) : null,
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: k => store.delete(k),
  clear: () => store.clear(),
};
globalThis.sessionStorage = globalThis.localStorage;
for (const prop of ['placeholder']) {
  Object.defineProperty(N.prototype, prop, {
    get() { return this.attrs[prop] ?? ''; },
    set(v) { this.attrs[prop] = String(v); },
  });
}
globalThis.fetch = async path => {
  const p = String(path);
  if (p.startsWith('/api/table-views')) return new Response(JSON.stringify({ views: [] }), { status: 200 });
  if (p.startsWith('/api/rules/catalogue/conversions')) return new Response(JSON.stringify({ records: [] }), { status: 200 });
  return new Response(JSON.stringify({}), { status: 200 });
};
"""


def _run_node(client_modules, body: str):
    dom_uri = (client_modules / 'dom.js').as_uri()
    tree_uri = (client_modules / 'rules_tree.js').as_uri()
    bulk_uri = (client_modules / 'bulk.js').as_uri()
    gen_uri = (client_modules / 'generated_tables.js').as_uri()
    script = (
        PREAMBLE
        + f"const ui = await import({json.dumps(dom_uri)});\n"
        + f"const tree = await import({json.dumps(tree_uri)});\n"
        + f"const bulk = await import({json.dumps(bulk_uri)});\n"
        + f"const gen = await import({json.dumps(gen_uri)});\n"
        + "ui.setWeekStart(0, 'UTC');\n"
        + body
        + "\nprocess.exit(0);\n"
    )
    proc = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_rules_tree_checkboxes_expose_disabled_why_and_never_use_aria_description(client_modules):
    """Live compiled rules_tree.js: enabled checkboxes have no disabled reason; waiting-for-approval, proposing,
    all-waiting/proposing groups and headers, and empty-line groups/headers all expose exact reasons via disabledWhy."""
    got = _run_node(
        client_modules,
        r"""
        const inspectBox = input => {
          const wrap = input.parentElement;
          const descIds = (input.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean);
          const descNodes = descIds.map(id => document.getElementById(id));
          const whyNodes = wrap ? wrap.querySelectorAll('.why-unavailable') : [];
          return {
            label: input.getAttribute('aria-label'),
            disabled: Boolean(input.disabled),
            ariaDescribedBy: input.getAttribute('aria-describedby'),
            ariaDescription: input.getAttribute('aria-description'),
            descText: descNodes.map(n => n?.textContent || '').join(' ').trim(),
            descSrOnly: descNodes.every(n => Boolean(n?.classList.contains('sr-only'))),
            descHidden: descNodes.some(n => Boolean(n?.hidden)),
            whyCount: whyNodes.length,
            inputTip: input.getAttribute('data-tip'),
            wrapTag: wrap?.tagName,
            labelledButtons: wrap?.closest('label') ? wrap.querySelectorAll('button').length : 0,
            wrapClass: wrap?.className || '',
            wrapTip: wrap?.getAttribute('data-tip') ?? null,
          };
        };

        const makeCtx = id => ({
          me: {
            identity_id: id,
            roles: ['coordinator'],
            catalogue_version: 2,
            organisation: { id: 'org-1', week_start: 0, timezone: 'UTC' },
            department: { id: 'dept-1', display_settings: { rule_catalogue: true } },
          },
          catalogues: {
            people: [], policies: [], exceptions: [], services: [], locations: [],
            assignment_types: [], categories: [], tags: [], memberships: [],
          },
          permits: (...k) => k.some(x => ui.hasAccess(['coordinator'], x)),
          refresh: async () => {},
          navigate() {},
          ready: async () => {},
        });

        const [tplA, tplB, tplC] = gen.RULE_CATALOGUE_V2.slice(0, 3);
        const makeLine = id => ({
          id, who: null, where: null,
          numbers: { max: { value: 4, level: 'mandatory' } },
          weekdays: [0, 1, 2, 3, 4, 5, 6], settings: {},
        });
        const makeEntry = (tpl, opts = {}) => ({
          ...tpl,
          family: opts.family ?? tpl.family,
          catalogue_version: 2,
          rule: opts.noRule ? null : {
            id: opts.policyId || ('policy-' + tpl.id),
            revision: 1,
            status: 'active',
            definition: { rule: { kind: 'catalogue', on: true, settings: {}, lines: opts.lines ?? [makeLine('line-' + tpl.id)] } },
          },
          proposed: opts.proposed ? { id: 'prop-' + tpl.id, status: 'proposed', definition: { rule: { kind: 'catalogue', on: true, settings: {}, lines: opts.lines ?? [makeLine('line-' + tpl.id)] } } } : null,
          reach: opts.reach ?? {},
          people: opts.people ?? 1,
          overlaps: 0,
        });

        const renderCase = (userId, families, entries, opts = {}) => {
          localStorage.clear();
          if (opts.openIds || opts.group || opts.filters) {
            localStorage.setItem(`rota.rules.tree.${userId}.dept-1`, JSON.stringify({
              mode: 'rules', q: '', filters: opts.filters || {}, conditions: null,
              group: opts.group ?? 'family', sort: null, then_sort: [],
              open: opts.openIds || [], wrap: [], hidden: [], order: [], widths: {},
              question_default: true,
            }));
          }
          const host = document.createElement('div');
          body.replaceChildren(host);
          const data = {
            families, entries, day: '2026-11-20', catalogue_version: 2, attention: [],
          };
          tree.rulesDatabase(makeCtx(userId), host, data, {
            parts: [], openTag() {}, navigate() {},
          }, true, async () => {}, null);
          const boxes = host.querySelectorAll('input.bulk-check').map(inspectBox);
          const anyAriaDescription = host.all().some(n => n.hasAttribute('aria-description'));
          return { boxes, anyAriaDescription };
        };

        // Case 1: Mixed view with one editable rule (opened) and one waiting-for-approval rule (opened) in separate families.
        const famsMixed = [{ id: 'fam-edit', name: 'Editable group' }, { id: 'fam-wait', name: 'Waiting group' }];
        const eEdit = makeEntry(tplA, { family: 'fam-edit', policyId: 'pol-edit' });
        const eWait = makeEntry(tplB, { family: 'fam-wait', policyId: 'pol-wait', proposed: true });
        const mixed = renderCase('u-mixed', famsMixed, [eEdit, eWait], { openIds: [eEdit.id, eWait.id] });

        // Case 2: All shown rules waiting for approval -> header, group, rule, and opened line checkboxes all disabled with reasons.
        const allWaiting = renderCase('u-wait', [{ id: 'fam-wait', name: 'Waiting group' }], [eWait], { openIds: [eWait.id] });

        // Case 3: Rule currently being proposed via bulk.markProposing -> proposing reason on rule, line, group, and header.
        const eProp = makeEntry(tplC, { family: 'fam-prop', policyId: 'pol-prop' });
        bulk.markProposing(['pol-prop'], true);
        const proposing = renderCase('u-prop', [{ id: 'fam-prop', name: 'Proposing group' }], [eProp], { openIds: [eProp.id] });

        // Case 4: Mix of waiting-for-approval + proposing in one group -> pending-change group/header reason.
        const mixedPending = renderCase('u-pend', [{ id: 'fam-pend', name: 'Pending group' }], [
          makeEntry(tplB, { family: 'fam-pend', policyId: 'pol-wait-2', proposed: true }),
          makeEntry(tplC, { family: 'fam-pend', policyId: 'pol-prop' }),
        ]);
        bulk.markProposing(['pol-prop'], false);

        // Case 5: Empty rule (0 lines, filtered by Availability = Empty) -> rule box enabled, group & header disabled with "No editable lines to select."
        const eEmpty = makeEntry(tplA, { family: 'fam-empty', noRule: true, lines: [] });
        const emptyOnly = renderCase('u-empty', [{ id: 'fam-empty', name: 'Empty group' }], [eEmpty], {
          filters: { availability: ['Empty'] },
        });

        console.log(JSON.stringify({
          names: { edit: eEdit.name, wait: eWait.name, prop: eProp.name, empty: eEmpty.name },
          mixed, allWaiting, proposing, mixedPending, emptyOnly,
        }));
        """,
    )

    names = got['names']

    def by_label(case_data, label):
        matches = [b for b in case_data['boxes'] if b['label'] == label]
        assert len(matches) == 1, (label, case_data['boxes'])
        return matches[0]

    def assert_enabled(box):
        assert box['disabled'] is False, box
        assert box['ariaDescribedBy'] is None, box
        assert box['ariaDescription'] is None, box
        assert box['descText'] == '', box
        assert box['whyCount'] == 0, box
        assert box['inputTip'] is None, box
        assert box['wrapTip'] is None, box
        assert (box['wrapTag'], box['wrapClass']) == ('LABEL', 'dt-check-hit'), box  # its native 24 px / 44 px target

    def assert_disabled_with(box, expected):
        assert box['disabled'] is True, box
        assert box['ariaDescription'] is None, box
        assert box['ariaDescribedBy'] and box['ariaDescribedBy'].startswith('why-'), box
        assert box['descText'] == expected, box
        assert box['descSrOnly'] is True, box
        assert box['descHidden'] is False, box
        assert box['whyCount'] == 1, box
        assert box['inputTip'] == expected, box
        assert 'dt-check-hit' in box['wrapClass'], box
        assert (box['wrapTag'], box['labelledButtons']) == ('SPAN', 0), box  # HTML: a label holds no second control
        assert box['wrapTip'] == expected, box

    for key in ('mixed', 'allWaiting', 'proposing', 'mixedPending', 'emptyOnly'):
        assert got[key]['anyAriaDescription'] is False, key

    # Case 1: Mixed editable + waiting rules.
    mixed = got['mixed']
    assert_enabled(by_label(mixed, 'Select all lines shown'))
    assert_enabled(by_label(mixed, 'Select Editable group'))
    assert_enabled(by_label(mixed, f"Select {names['edit']}"))
    assert_enabled(by_label(mixed, f"Select line 1 of {names['edit']}"))

    wait_reason = f"{names['wait']} already has a change waiting for approval."
    assert_disabled_with(by_label(mixed, 'Select Waiting group'), 'Every rule here already has a change waiting for approval.')
    assert_disabled_with(by_label(mixed, f"Select {names['wait']}"), wait_reason)
    assert_disabled_with(by_label(mixed, f"Select line 1 of {names['wait']}"), wait_reason)

    # Case 2: All waiting for approval.
    all_waiting = got['allWaiting']
    assert_disabled_with(by_label(all_waiting, 'Select all lines shown'), 'Every rule here already has a change waiting for approval.')
    assert_disabled_with(by_label(all_waiting, 'Select Waiting group'), 'Every rule here already has a change waiting for approval.')
    assert_disabled_with(by_label(all_waiting, f"Select {names['wait']}"), wait_reason)
    assert_disabled_with(by_label(all_waiting, f"Select line 1 of {names['wait']}"), wait_reason)

    # Case 3: Currently being proposed.
    proposing = got['proposing']
    prop_reason = f"A change to {names['prop']} is being proposed."
    assert_disabled_with(by_label(proposing, 'Select all lines shown'), 'Every rule here has a change being proposed.')
    assert_disabled_with(by_label(proposing, 'Select Proposing group'), 'Every rule here has a change being proposed.')
    assert_disabled_with(by_label(proposing, f"Select {names['prop']}"), prop_reason)
    assert_disabled_with(by_label(proposing, f"Select line 1 of {names['prop']}"), prop_reason)

    # Case 4: Mixed waiting + proposing in one group.
    mixed_pending = got['mixedPending']
    assert_disabled_with(by_label(mixed_pending, 'Select all lines shown'), 'Every rule here already has a pending change.')
    assert_disabled_with(by_label(mixed_pending, 'Select Pending group'), 'Every rule here already has a pending change.')

    # Case 5: Empty rules only (0 lines) -> rule box stays selectable; group & header explain why select-all is unavailable.
    empty_only = got['emptyOnly']
    assert_enabled(by_label(empty_only, f"Select {names['empty']}"))
    assert_disabled_with(by_label(empty_only, 'Select all lines shown'), 'No editable lines to select.')
    assert_disabled_with(by_label(empty_only, 'Select Empty group'), 'No editable lines to select.')


def test_disabled_why_toggles_quiet_checkbox_description_and_tooltip_cleanly(client_modules):
    """Shared disabledWhy helper on a checkbox inside checkTarget sets and clears disabled, aria-describedby,
    sr-only .why-unavailable, and data-tip on both the input and its .dt-check-hit target."""
    got = _run_node(
        client_modules,
        r"""
        const input = ui.el('input', { type: 'checkbox', class: 'bulk-check', 'aria-label': 'Select rule' });
        body.append(ui.checkTarget(input));

        ui.disabledWhy(input, 'A change is waiting for approval.', [], undefined, true);
        const hintId = input.getAttribute('aria-describedby');
        const hint = hintId ? document.getElementById(hintId) : null;
        const whileDisabled = {
          disabled: Boolean(input.disabled),
          hintId,
          hintText: hint?.textContent || '',
          hintSrOnly: Boolean(hint?.classList.contains('sr-only')),
          hintHidden: Boolean(hint?.hidden),
          inputTip: input.getAttribute('data-tip'),
          wrapTip: input.parentElement.getAttribute('data-tip'),
        };

        ui.disabledWhy(input, '', [], undefined, true);
        const afterEnabled = {
          disabled: Boolean(input.disabled),
          ariaDescribedBy: input.getAttribute('aria-describedby'),
          hintText: hint?.textContent || '',
          hintHidden: Boolean(hint?.hidden),
          inputTip: input.getAttribute('data-tip'),
          wrapTip: input.parentElement.getAttribute('data-tip'),
        };

        console.log(JSON.stringify({ whileDisabled, afterEnabled }));
        """,
    )

    assert got['whileDisabled'] == {
        'disabled': True,
        'hintId': got['whileDisabled']['hintId'],
        'hintText': 'A change is waiting for approval.',
        'hintSrOnly': True,
        'hintHidden': False,
        'inputTip': 'A change is waiting for approval.',
        'wrapTip': 'A change is waiting for approval.',
    }
    assert got['whileDisabled']['hintId'] and got['whileDisabled']['hintId'].startswith('why-')
    assert got['afterEnabled'] == {
        'disabled': False,
        'ariaDescribedBy': None,
        'hintText': '',
        'hintHidden': True,
        'inputTip': None,
        'wrapTip': None,
    }


def test_rules_tree_checkbox_helper_uses_shared_disabled_why():
    """Static guard: Rules row/group/header checkboxes route disabled states through shared disabledWhy."""
    src = RULES_TREE_PATH.read_text(encoding='utf-8')
    assert "function box(label:string,keys:string[],why='')" in src
    assert 'if(why)disabledWhy(b,why,[],undefined,true);' in src
    assert 'aria-description' not in src


def test_a_disabled_selection_box_is_covered_by_one_help_button_while_it_has_a_reason(client_modules):
    """The disabled input takes no focus and no tap: one real help button (the shared data-help tap and focus) over its
    target says the reason. A new reason changes its words, the end of it removes it and hands its focus to the box.
    The button never stands in a label (HTML: a label holds no labelable element but its own control): the target is a span
    while the box is held, in the same place with the same class, and the box's own native label otherwise."""
    got = _run_node(
        client_modules,
        r"""
        const input = ui.el('input', { type: 'checkbox', class: 'bulk-check', 'aria-label': 'Select rule' });
        const list = ui.el('div', {}, ui.el('i'), ui.checkTarget(input), ui.el('b'));
        body.append(list);
        const shape = () => ({ tags: list.children.map(n => n.tagName), cls: input.parentElement.className,
          inLabel: input.parentElement.querySelectorAll('button').filter(b => b.closest('label')).length,
          hints: list.querySelectorAll('.why-unavailable').length, boxes: list.querySelectorAll('input').length });
        const shapes = [shape()];
        const snap = () => input.parentElement.querySelectorAll('button').map(b => ({
          name: b.getAttribute('aria-label'), type: b.getAttribute('type'), help: b.hasAttribute('data-help'),
          tip: b.getAttribute('data-tip'), text: b.textContent, last: input.parentElement.children.at(-1) === b,
          described: document.getElementById(b.getAttribute('aria-describedby'))?.textContent,
        }));
        const before = snap();
        ui.disabledWhy(input, 'A change is being proposed.', [], undefined, true);
        const first = snap(), ask = input.parentElement.querySelector('button'), held = input.parentElement;
        shapes.push(shape());
        ui.disabledWhy(input, 'A change is waiting for approval.', [], undefined, true);
        const second = snap(), same = input.parentElement === held && held.querySelector('button') === ask;
        shapes.push(shape());
        ask?.focus();
        ui.disabledWhy(input, '', [], undefined, true);
        const after = snap(), focused = document.activeElement === input;
        shapes.push(shape());
        // Any other quiet control (a button) has no target of its own to cover: it gains no second button.
        const plain = ui.el('button', { type: 'button' }, 'Calculate'), row = ui.el('div', {}, plain);
        body.append(row);
        ui.disabledWhy(plain, 'Already calculating.', [], undefined, true);
        console.log(JSON.stringify({ before, first, second, same, after, focused, shapes, buttons: row.querySelectorAll('button').length }));
        """,
    )
    ask = {'name': 'Why unavailable', 'type': 'button', 'help': True, 'text': '', 'last': True}
    assert got['before'] == got['after'] == []
    assert got['first'] == [{**ask, 'tip': 'A change is being proposed.', 'described': 'A change is being proposed.'}]
    assert got['second'] == [{**ask, 'tip': 'A change is waiting for approval.', 'described': 'A change is waiting for approval.'}]
    assert got['same'] is True and got['focused'] is True and got['buttons'] == 1
    label = {'tags': ['I', 'LABEL', 'B'], 'cls': 'dt-check-hit', 'inLabel': 0, 'boxes': 1}
    span = {**label, 'tags': ['I', 'SPAN', 'B'], 'hints': 1}
    assert got['shapes'] == [{**label, 'hints': 0}, span, span, {**label, 'hints': 1}]
