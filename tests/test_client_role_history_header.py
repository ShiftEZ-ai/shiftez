"""Client unit tests for Access -> Role history "Last day" column header and table controls.

Runs the real compiled `accessPage(..., 'history')` cut from `app.js` against the real compiled
`dataTable` (`table_view.js`), `dom.js`, `date_picker.js`, and `generated.js` in Node so that:
1. The Role history `until` column header (`th[data-col="until"]`, header button, `aria-label`,
   and resize grip) reads `"Last day"` and never `"Until (included)"`.
2. Role history's Sort menu and View / Properties column picker both label the column `"Last day"`
   and never `"Until (included)"`.
3. Inclusive date semantics remain intact: an exclusive `ends_on` of `2026-11-01` displays
   `31 Oct 2026` (`lastIncludedDate`), `ends_on: null` displays `No end date`, and sorting orders
   dated grants before open-ended grants ascending and reverses descending.
"""
import json
import subprocess

from tests.test_client_app_fragments import cut
from tests.test_client_form_answers import FORM_DOM

TABLE_DOM = FORM_DOM + r"""
globalThis.Element = N;
const _origSetAttr = N.prototype.setAttribute;
N.prototype.setAttribute = function (k, v) {
  _origSetAttr.call(this, k, v);
  if (k.startsWith('data-')) {
    const prop = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
    this.dataset[prop] = String(v);
  }
};
const _origRmAttr = N.prototype.removeAttribute;
N.prototype.removeAttribute = function (k) {
  _origRmAttr.call(this, k);
  if (k.startsWith('data-')) {
    const prop = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
    delete this.dataset[prop];
  }
};
Object.defineProperty(N.prototype, 'placeholder', {
  get() { return this.attrs.placeholder ?? ''; },
  set(v) { this.attrs.placeholder = String(v); },
  configurable: true,
});
Object.defineProperty(N.prototype, 'hidden', {
  get() { return 'hidden' in this.attrs; },
  set(v) { if (v) this.attrs.hidden = ''; else delete this.attrs.hidden; },
  configurable: true,
});
Object.defineProperty(N.prototype, 'disabled', {
  get() { return !!this._disabled; },
  set(v) { this._disabled = !!v; if (v) this.attrs.disabled = ''; else delete this.attrs.disabled; },
  configurable: true,
});
Object.defineProperty(N.prototype, 'checked', {
  get() { return !!this._checked; },
  set(v) { this._checked = !!v; },
  configurable: true,
});
Object.defineProperty(N.prototype, 'childElementCount', {
  get() { return this.children.length; },
  configurable: true,
});
Object.defineProperty(N.prototype, 'rows', {
  get() { return this.querySelectorAll('tr'); },
  configurable: true,
});
Object.defineProperty(N.prototype, 'cells', {
  get() { return this.children.filter(c => c.tagName === 'TH' || c.tagName === 'TD'); },
  configurable: true,
});
Object.defineProperty(N.prototype, 'tHead', {
  get() { return this.children.find(c => c.tagName === 'THEAD') || null; },
  configurable: true,
});
Object.defineProperty(N.prototype, 'tabIndex', {
  get() { return Number(this.attrs.tabindex ?? -1); },
  set(v) { this.attrs.tabindex = String(v); },
  configurable: true,
});
N.prototype.getBoundingClientRect = function () {
  return {top: 40, left: 40, right: 200, bottom: 72, width: 160, height: 32};
};
N.prototype.scrollIntoView = function () {};
const _origDispatch = EventTarget.prototype.dispatchEvent;
N.prototype.dispatchEvent = function (ev) {
  let cur = this;
  while (cur) {
    _origDispatch.call(cur, ev);
    cur = ev.bubbles ? cur.parentElement : null;
  }
  return true;
};
const _origMatches = N.prototype.matches;
N.prototype.matches = function (s) {
  const t = s.trim();
  if (t === '[data-col]') return 'data-col' in this.attrs;
  if (t === '[data-row]') return 'data-row' in this.attrs;
  const attrEq = /^([a-z0-9_-]*)\[([a-z0-9_-]+)="([^"]*)"\]$/i.exec(t);
  if (attrEq) {
    const [, tag, attr, val] = attrEq;
    if (tag && this.tagName !== tag.toUpperCase()) return false;
    return this.attrs[attr] === val;
  }
  return _origMatches.call(this, s);
};
globalThis.CSS = {escape: s => String(s)};
globalThis.requestAnimationFrame = cb => { cb(0); return 1; };
globalThis.cancelAnimationFrame = () => {};
globalThis.ResizeObserver = class { observe() {} disconnect() {} };
globalThis.MutationObserver = class { observe() {} disconnect() {} };
globalThis.matchMedia = () => ({matches: false, addEventListener() {}, removeEventListener() {}});
const _store = new Map();
globalThis.localStorage = {
  getItem: k => _store.get(k) ?? null,
  setItem: (k, v) => _store.set(k, String(v)),
  removeItem: k => _store.delete(k),
};
globalThis.sessionStorage = {
  getItem: () => null,
  setItem() {},
  removeItem() {},
};
document.cookie = '';
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, innerHeight: 900, innerWidth: 1440, scrollY: 0, scrollX: 0,
  location: {origin: 'http://localhost', pathname: '/', hash: '#access/history', href: 'http://localhost/#access/history'},
});
globalThis.fetch = async () => new Response(JSON.stringify({views: [], defaults: {}}), {
  status: 200,
  headers: {'Content-Type': 'application/json'},
});
"""


def _run_role_history(client_modules, script_body):
    app_src = (client_modules / 'app.js').read_text(encoding='utf-8')
    role_order = cut(app_src, r'\n(const ROLE_ORDER = \[.*?\];)\n')
    access_fn = cut(app_src, r'\n(async function accessPage\(target, data, tab\) \{.*?\n\})\n')

    dom_uri = json.dumps((client_modules / 'dom.js').as_uri())
    picker_uri = json.dumps((client_modules / 'date_picker.js').as_uri())
    gen_uri = json.dumps((client_modules / 'generated.js').as_uri())
    terms_uri = json.dumps((client_modules / 'terms.js').as_uri())
    bulk_uri = json.dumps((client_modules / 'bulk.js').as_uri())
    table_uri = json.dumps((client_modules / 'table_view.js').as_uri())
    accounts_uri = json.dumps((client_modules / 'accounts.js').as_uri())

    harness = TABLE_DOM + f"""
(async () => {{
const domHelpers = await import({dom_uri});
const datePicker = await import({picker_uri});
const generated = await import({gen_uri});
const termsMod = await import({terms_uri});
const bulkMod = await import({bulk_uri});
const tableMod = await import({table_uri});
const accountsMod = await import({accounts_uri});

bulkMod.setBulkContext({{conditionFields: () => [], choices: () => undefined, permits: () => true, labelOf: (_, id) => id}});
domHelpers.setWeekStart(1, 'UTC');

const {{
  el, button, formButton, sectionHead, showDialog, note, formDialog, field, select, area,
  notify, formatDate, formatTime, dateUnits, statusBadge, viewOnlyBadge, plural, withIcon,
  departmentToday, CAPABILITY, roleForCapability, roleLabel,
}} = domHelpers;
const {{lastDayIncluded, dateRange, dateValue, lastIncludedDate}} = datePicker;
const {{INSTALLATION_ADMIN_ROLE, ROLE_NAMES}} = generated;
const {{TERMS}} = termsMod;
const {{dataTable}} = tableMod;
const {{
  accessPeopleEmptyState, orderSignInIdentities, signInStatusRank,
  signInCell, signInDetailsText, signInPersonText,
}} = accountsMod;

const me = {{identity_id: 'id-admin', roles: [roleForCapability(CAPABILITY.ADMIN)]}};
const permits = () => true;
const may = () => true;
const zone = () => 'UTC';
const get = async () => ({{people: []}});
const ctx = () => ({{}});
const rows = () => [];
const fullNameOf = () => '';
const peopleChoices = () => [];
const inviteDialog = () => {{}};
const onboardingPanel = () => {{}};
const refresh = async () => {{}};
const navigate = () => {{}};
const command = async () => ({{}});
const grantRefusal = () => '';
const grantOverlap = () => '';
const activeOn = (b, day) => !b.revoked && b.starts_on <= day && (!b.ends_on || b.ends_on > day);
const runBulk = async () => {{}};
const confirmAction = () => {{}};
const linkDialog = () => {{}};
const PARTS = {{accounts: async () => ({{accessPeopleEmptyState, inviteDialog, linkDialog, onboardingPanel, orderSignInIdentities,
  signInCell, signInDetailsText, signInPersonText, signInStatusRank}})}};

{role_order}
{access_fn}

const accessPayload = {{
  accounts_enabled: true,
  accounts: {{}},
  identities: [
    {{id: 'id-admin', display_name: 'Department Admin', disabled: false, revision: 1}},
    {{id: 'id-coord', display_name: 'Rota Coordinator', disabled: false, revision: 1}},
  ],
  bindings: [
    {{id: 'b-open', identity_id: 'id-admin', role: roleForCapability(CAPABILITY.ADMIN), starts_on: '2026-01-01', ends_on: null, revoked: false, revision: 1}},
    {{id: 'b-oct', identity_id: 'id-coord', role: roleForCapability(CAPABILITY.COORDINATOR), starts_on: '2026-10-01', ends_on: '2026-11-01', revoked: false, revision: 1}},
    {{id: 'b-dec', identity_id: 'id-coord', role: roleForCapability(CAPABILITY.APPROVER), starts_on: '2026-11-01', ends_on: '2026-12-16', revoked: false, revision: 1}},
  ],
}};

const target = el('main', {{id: 'main'}});
document.body.append(target);
await accessPage(target, Promise.resolve(accessPayload), 'history');

{script_body}
process.exit(0);
}})().catch(err => {{ console.error(err); process.exit(1); }});
"""
    out = subprocess.run(['node', '--input-type=module', '-e', harness],
                         capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stdout + out.stderr
    return json.loads(out.stdout)


def test_role_history_column_header_sort_and_view_use_last_day(client_modules):
    """Role history uses 'Last day' on its table header, resize grip, Sort menu, and View column picker,
    never 'Until (included)', while preserving inclusive last-day date display and sorting."""
    got = _run_role_history(client_modules, r"""
const textOf = n => (n?.textContent || '').replace(/\s+/g, ' ').trim();
const thead = target.querySelector('thead');
const headers = thead.querySelectorAll('th').filter(th => 'data-col' in th.attrs).map(th => ({
  col: th.attrs['data-col'],
  ariaLabel: th.attrs['aria-label'] || '',
  buttonText: textOf(th.querySelector('.dt-sort')),
  gripLabel: th.querySelector('.dt-resize')?.attrs['aria-label'] || '',
}));

const initialDomText = textOf(target);

// Open Sort toolbar popover, add a sort row, and collect offered sort column labels.
const sortBtn = target.querySelectorAll('button').find(b => b.attrs['aria-label'] === 'Sort');
sortBtn.click();
const sortDialog = document.body.querySelector('.popover');
const addSortBtn = sortDialog.querySelectorAll('button').find(b => textOf(b) === '+ Add sort');
if (addSortBtn) addSortBtn.click();
const sortText = textOf(sortDialog);
const sortOptions = sortDialog.querySelectorAll('select')[0]?.querySelectorAll('option').map(o => textOf(o)) || [];
const deleteSortBtn = sortDialog.querySelectorAll('button').find(b => textOf(b) === 'Delete sort');
if (deleteSortBtn) { deleteSortBtn.click(); deleteSortBtn.click(); }
sortBtn.click();

// Open View settings toolbar popover and collect column-picker property labels.
const viewBtn = target.querySelectorAll('button').find(b => (b.attrs['aria-label'] || '').startsWith('View settings'));
viewBtn.click();
const viewDialog = document.body.querySelector('.popover');
const viewText = textOf(viewDialog);
viewBtn.click();

// Read rendered cells for the `until` column by row id.
const dataRows = () => target.querySelector('tbody').querySelectorAll('tr').filter(tr => 'data-row' in tr.attrs);
const cellsByRow = Object.fromEntries(
  dataRows().map(tr => [
    tr.attrs['data-row'],
    textOf(tr.querySelectorAll('td').find(td => td.attrs['data-col'] === 'until')),
  ])
);

// Sort ascending then descending via the Last day column header menu.
const untilHeaderBtn = () => target.querySelector('thead').querySelectorAll('th').find(th => th.attrs['data-col'] === 'until').querySelector('.dt-sort');
untilHeaderBtn().click();
const colMenu = document.body.querySelector('.popover');
const colMenuLabel = colMenu.querySelector('.menu-list')?.attrs['aria-label'] || '';
const ascBtn = colMenu.querySelectorAll('button').find(b => textOf(b).includes('Sort A → Z'));
ascBtn.click();
const ascOrder = dataRows().map(tr => tr.attrs['data-row']);

untilHeaderBtn().click();
const colMenu2 = document.body.querySelector('.popover');
const descBtn = colMenu2.querySelectorAll('button').find(b => textOf(b).includes('Sort Z → A'));
descBtn.click();
const descOrder = dataRows().map(tr => tr.attrs['data-row']);

console.log(JSON.stringify({
  headers,
  colMenuLabel,
  initialDomHasOldLabel: initialDomText.includes('Until (included)'),
  sortText,
  sortOptions,
  viewText,
  cellsByRow,
  ascOrder,
  descOrder,
}));
""")

    until_header = next(h for h in got['headers'] if h['col'] == 'until')
    assert until_header == {
        'col': 'until',
        'ariaLabel': 'Last day',
        'buttonText': 'Last day',
        'gripLabel': 'Resize Last day column',
    }
    assert got['colMenuLabel'] == 'Last day column'
    assert [h['buttonText'] for h in got['headers']] == ['Role', 'From', 'Last day', 'State']
    assert not got['initialDomHasOldLabel']

    assert 'Last day' in got['sortText']
    assert 'Until (included)' not in got['sortText']
    if got['sortOptions']:
        assert 'Last day' in got['sortOptions']
        assert 'Until (included)' not in got['sortOptions']

    assert 'Last day' in got['viewText']
    assert 'Until (included)' not in got['viewText']

    # Inclusive date semantics: exclusive ends_on is shifted back by one day; null shows No end date.
    assert got['cellsByRow'] == {
        'b-open': 'No end date',
        'b-oct': '31 Oct 2026',
        'b-dec': '15 Dec 2026',
    }

    # Ascending orders finite grants by date (oct < dec) within Rota Coordinator's group; descending reverses.
    coord_asc = [r for r in got['ascOrder'] if r != 'b-open']
    coord_desc = [r for r in got['descOrder'] if r != 'b-open']
    assert coord_asc == ['b-oct', 'b-dec']
    assert coord_desc == ['b-dec', 'b-oct']
