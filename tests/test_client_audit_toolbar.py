"""Compiled-client and schema tests for the System > Audit log full collection toolbar.

Verifies that Audit log uses the shared collectionToolbar in canonical TOOLBAR_SLOTS order
(Saved view, Search, Filter, Group, Sort, View settings, actions Export CSV), preserves
server-wide filtering, search, sorting, pagination (.dt-pager), and shared badge palette
chips without narrowing filtering to the loaded page, and persists valid TableViewDefinition
saved views cleanly across account resets.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from packages.contracts.schemas import TableViewDefinition
from tests.test_client_empty_picker_next_steps import PICKER_DOM

ROOT = Path(__file__).resolve().parents[1]
APP_TS = ROOT / 'apps/web/src/app.ts'
APP_CSS = ROOT / 'apps/web/public/assets/app.css'


def _cut_audit_section(app_js: str) -> str:
    start = app_js.index('let auditOffset = 0;')
    end = app_js.index('\nfunction selfApprovedPanel()', start)
    return app_js[start:end]


def _run_audit_node(client_modules: Path, body: str) -> dict:
    app_js = (client_modules / 'app.js').read_text(encoding='utf-8')
    audit_section = _cut_audit_section(app_js)
    script = (
        PICKER_DOM
        + r"""
globalThis.Element = N;
globalThis.HTMLElement = N;
globalThis.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
globalThis.window.matchMedia = globalThis.matchMedia;
globalThis.requestAnimationFrame = fn => setTimeout(fn, 0);
globalThis.MutationObserver = class { observe() {} disconnect() {} };
globalThis.location = { hash: '#system/audit', search: '', pathname: '/' };
globalThis.localStorage = { getItem() { return null; }, setItem() {}, removeItem() {} };
globalThis.sessionStorage = { getItem() { return null; }, setItem() {}, removeItem() {} };
document.createDocumentFragment = () => new N('fragment');
Object.defineProperty(N.prototype, 'placeholder', {
  get() { return String(this.attrs.placeholder ?? ''); },
  set(v) { this.attrs.placeholder = String(v); },
  configurable: true,
});
Object.defineProperty(N.prototype, 'hidden', {
  get() { return 'hidden' in this.attrs; },
  set(v) { if (v) this.attrs.hidden = ''; else delete this.attrs.hidden; },
  configurable: true,
});
Object.defineProperty(N.prototype, 'checked', {
  get() { return Boolean(this._checked); },
  set(v) { this._checked = Boolean(v); },
  configurable: true,
});
const prevMatches = N.prototype.matches;
N.prototype.matches = function (selector) {
  return String(selector).split(',').some(raw => {
    const part = raw.trim();
    if (!part) return false;
    if (part === '[hidden]') return this.hidden;
    if (/^h[1-6]$/.test(part)) return this.tagName === part.toUpperCase();
    const attrEq = part.match(/^\[([a-zA-Z0-9_-]+)=["']?([^"'\]]+)["']?\]$/);
    if (attrEq) return this.getAttribute(attrEq[1]) === attrEq[2];
    if (part.startsWith('.')) {
      const classes = part.slice(1).split('.').filter(Boolean);
      return classes.every(c => this.classList.contains(c));
    }
    return prevMatches.call(this, part);
  });
};
const prevSetAttr = N.prototype.setAttribute;
N.prototype.setAttribute = function (k, v) {
  prevSetAttr.call(this, k, v);
  if (k.startsWith('data-')) {
    const prop = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
    this.dataset[prop] = String(v);
  }
};
const prevAppend = N.prototype.append;
N.prototype.append = function (...items) {
  for (const item of items) {
    if (item && item instanceof N && item.tagName === 'FRAGMENT') {
      prevAppend.call(this, ...item.kids);
    } else {
      prevAppend.call(this, item);
    }
  }
};
const prevReplaceChildren = N.prototype.replaceChildren;
N.prototype.replaceChildren = function (...items) {
  const flat = [];
  for (const item of items) {
    if (item && item instanceof N && item.tagName === 'FRAGMENT') flat.push(...item.kids);
    else flat.push(item);
  }
  prevReplaceChildren.call(this, ...flat);
};
const prevClick = N.prototype.click;
N.prototype.click = function () {
  if (this.tagName === 'INPUT' && this.attrs.type === 'checkbox') {
    this.checked = !this.checked;
    this.dispatchEvent(new Event('change', { bubbles: true }));
    return;
  }
  prevClick.call(this);
};
"""
        + f"const MODULE_DIR = {json.dumps(str(client_modules))};\n"
        + "const { pathToFileURL } = await import('node:url');\n"
        + "const loadModule = file => import(pathToFileURL(MODULE_DIR + '/' + file).href);\n"
        + r"""
const generatedModule = await loadModule('generated.js');
const domModule = await loadModule('dom.js');
const apiModule = await loadModule('api.js');
const tableModule = await loadModule('table_view.js');
const searchModule = await loadModule('search.js');
const datePickerModule = await loadModule('date_picker.js');
const personLabelModule = await loadModule('person_label.js');

const { AUDIT_ACTION_CATALOGUE, AUDIT_GROUPS: AUDIT_GROUP_LABELS } = generatedModule;
const { auditReference, auditValueLines, copyAuditReference } = await loadModule('settings_history.js');
const openedDetails = [];
const openAuditDetail = (events, summary) => openedDetails.push([events.map(e => e.id), summary]);
const { aOrAn, el, button, select, field, footerStatus, empty, notify, alive, badge, iconButton, isolate, dateFormatter, formatDate, formatTime, toLocal, plural, rovingList, collator, byLabel } = domModule;
const { sessionChanged, newest, clearSessionState } = apiModule;
const { collectionToolbar, savedViewItems, fetchViews, openingView, renderPager, clearTableViews, TOOLBAR_SLOTS } = tableModule;
const { normalSearch, serverCapability } = searchModule;
const { dateValue, dateRange } = datePickerModule;
const { personName, personRef } = personLabelModule;

let auditZone = 'UTC';
const zone = () => auditZone;
const navigate = () => {};
const singularOf = () => 'record';
const kindLabel = () => '';
const find = () => undefined;

const requestedUrls = [];
const exportedUrls = [];
const samplePeople = [
  { id: 'id-01', display_name: 'Staff 01' },
  { id: 'id-02', display_name: 'Staff 02' },
];
const defaultEvents = [
  {
    id: 'ev-1', kind: 'workspace', action: 'workspace.publish', target_label: 'October rota',
    actor_id: 'id-01', actor_display_name: 'Staff 01', actor_person_id: 'p-01',
    created_at: '2026-10-05T10:15:00Z', reason: 'Published monthly schedule for the department',
    correlation_id: 'corr-001', detail: {},
  },
  {
    id: 'ev-2', kind: 'policy', action: 'policy.activate', target_label: 'Rest limit v2',
    actor_id: 'id-02', actor_display_name: 'Staff 02', actor_person_id: 'p-02',
    created_at: '2026-10-05T09:10:00Z', reason: 'Approved rest rule update',
    correlation_id: 'corr-002', detail: {},
  },
  {
    id: 'ev-3', kind: 'auth', action: 'auth.sign_in', target_label: null,
    actor_id: 'id-02', actor_display_name: 'Staff 02', actor_person_id: 'p-02',
    created_at: '2026-10-04T08:05:00Z', reason: 'Signed in',
    correlation_id: 'corr-003', detail: {},
  },
  {
    id: 'ev-4', kind: 'auth', action: 'auth.sign_in', target_label: null,
    actor_id: 'id-02', actor_display_name: 'Staff 02', actor_person_id: 'p-02',
    created_at: '2026-10-04T08:00:00Z', reason: 'Signed in',
    correlation_id: 'corr-004', detail: {},
  },
];
let nextReply = () => ({ events: defaultEvents, people: samplePeople, has_more: true });
let viewsReply = () => ({ views: [] });
let viewsFailOnce = false;
let savedViewsPost = [];

const get = async path => {
  requestedUrls.push(String(path));
  return nextReply(String(path));
};
const download = path => {
  exportedUrls.push(String(path));
};
globalThis.fetch = async (path, init) => {
  const url = String(path);
  if (url.startsWith('/api/table-views')) {
    if (viewsFailOnce) {
      viewsFailOnce = false;
      return new Response(JSON.stringify({ detail: 'Temporary view store failure' }), {
        status: 503, headers: { 'content-type': 'application/json' },
      });
    }
    return json(viewsReply());
  }
  if (url.startsWith('/api/commands')) {
    const payload = JSON.parse(init?.body || '{}');
    savedViewsPost.push(payload);
    return json({ ok: true, id: 'view-new', revision: 1 });
  }
  return json({});
};
clearSessionState();
clearTableViews();
"""
        + audit_section
        + "\n"
        + body
    )
    proc = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_audit_toolbar_renders_canonical_slot_order_and_shared_controls(client_modules):
    got = _run_audit_node(client_modules, r"""
const host = el('div', { id: 'main' });
document.body.append(host);
await auditPage(host);
await settle();

const bar = host.querySelector('.dt-toolbar');
const emittedSlots = bar.children.map(n => n.attrs['data-toolbar-slot'] || '');
const visibleSlots = bar.children.filter(n => !n.hidden).map(n => n.attrs['data-toolbar-slot'] || '');
const exportBtn = bar.all().find(n => n.tagName === 'BUTTON' && n.textContent.trim() === 'Export CSV');
const exportJsonlBtn = bar.all().find(n => n.tagName === 'BUTTON' && n.textContent.trim() === 'Export JSONL (SIEM)');
const savedBtn = bar.querySelector('.dt-saved');
const groupBtn = bar.children.find(n => n.attrs['data-toolbar-slot'] === 'group');
const sortBtn = bar.children.find(n => n.attrs['data-toolbar-slot'] === 'sort');
const viewBtn = bar.children.find(n => n.attrs['data-toolbar-slot'] === 'view');
const filterBtn = bar.children.find(n => n.attrs['data-toolbar-slot'] === 'filter');
const pager = host.querySelector('.dt-pager');
const footer = host.querySelector('.footer-status');
const kindChips = host.all()
  .filter(n => n.classList.contains('audit-kind'))
  .map(n => ({ text: n.textContent.trim(), cls: n.className }));

console.log(JSON.stringify({
  toolbarSlots: [...TOOLBAR_SLOTS],
  emittedSlots,
  visibleSlots,
  exportSlot: exportBtn?.attrs['data-toolbar-slot'] || '',
  exportClasses: exportBtn?.className || '',
  exportJsonlSlot: exportJsonlBtn?.attrs['data-toolbar-slot'] || '',
  exportJsonlClasses: exportJsonlBtn?.className || '',
  savedLabel: savedBtn?.textContent.trim() || '',
  groupLabel: groupBtn?.textContent.trim() || '',
  groupOn: groupBtn?.classList.contains('on') || false,
  sortOn: sortBtn?.classList.contains('on') || false,
  viewOn: viewBtn?.classList.contains('on') || false,
  filterLabel: filterBtn?.attrs['aria-label'] || '',
  pagerText: pager?.textContent.trim() || '',
  footerText: footer?.textContent.trim() || '',
  kindChips,
  firstRequest: requestedUrls[0] || '',
}));
process.exit(0);
""")
    assert got['emittedSlots'] == ['saved', 'search', 'filter', 'group', 'sort', 'view', 'actions', 'actions', 'filtered']
    assert got['visibleSlots'] == ['saved', 'search', 'filter', 'group', 'sort', 'view', 'actions', 'actions']
    assert got['exportSlot'] == 'actions'
    assert 'secondary' in got['exportClasses']
    assert got['exportJsonlSlot'] == 'actions'
    assert 'secondary' in got['exportJsonlClasses']
    assert got['savedLabel'] == 'Default view'
    assert got['groupLabel'] == 'Group: Day'
    assert got['groupOn'] is False
    assert got['sortOn'] is False
    assert got['viewOn'] is False
    assert got['filterLabel'] == 'Filter'
    assert got['pagerText'] == 'Page 1'
    assert got['footerText'] == '1–4 changes'
    assert got['firstRequest'] == '/api/audit?offset=0&'
    shared_tones = {'ok', 'warn', 'err', 'info', 'draft', 'neutral'}
    assert len(got['kindChips']) == 3  # two consecutive sign-ins fold into one row
    for chip in got['kindChips']:
        classes = set(chip['cls'].split())
        assert 'badge' in classes and 'audit-kind' in classes
        assert len(classes & shared_tones) == 1


def test_audit_server_wide_filtering_sorting_export_and_saved_views(client_modules):
    got = _run_audit_node(client_modules, r"""
const savedViewDef = {
  filters: { kind: ['rules'], actor_id: ['id-02'], from: ['2026-10-01'], to: ['2026-10-31'] },
  conditions: null,
  q: 'rest',
  search_options: null,
  group: 'person',
  sort: ['person', 'asc'],
  then_sort: [['created_at', 'desc']],
  hidden: ['reference'],
  wrap: ['reason'],
};
viewsReply = () => ({
  views: [{ id: 'view-rules', name: 'Rule changes by person', revision: 1, scope: 'personal', is_default: false, definition: savedViewDef }],
});

const host = el('div', { id: 'main' });
document.body.append(host);
await auditPage(host);
await settle();

const bar = host.querySelector('.dt-toolbar');
const savedBtn = bar.querySelector('.dt-saved');
const sortBtn = bar.children.find(n => n.attrs['data-toolbar-slot'] === 'sort');
const groupBtn = bar.children.find(n => n.attrs['data-toolbar-slot'] === 'group');
const viewBtn = bar.children.find(n => n.attrs['data-toolbar-slot'] === 'view');
const exportBtn = bar.all().find(n => n.tagName === 'BUTTON' && n.textContent.trim() === 'Export CSV');
const exportJsonlBtn = bar.all().find(n => n.tagName === 'BUTTON' && n.textContent.trim() === 'Export JSONL (SIEM)');
const pager = host.querySelector('.dt-pager');

// 1. Advance to page 2, then apply server-wide sort -> offset resets to 0 and filter.sort hits /api/audit.
pager.all().find(n => n.tagName === 'BUTTON' && n.attrs['aria-label'] === 'Next page').click();
await settle();
const page2Url = requestedUrls.at(-1);

sortBtn.click();
const sortDialog = document.body.all().find(n => n.attrs.role === 'dialog' && n.attrs['aria-label'] === 'Sort');
const personSortOption = sortDialog.all().find(n => n.attrs.role === 'menuitemradio' && n.textContent.trim() === 'Person');
personSortOption.click();
await settle();
const afterFirstSortUrl = requestedUrls.at(-1);

// Add secondary sort key (+ Add sort) -> hits /api/audit with sort + then_sort.
const addSortBtn = sortDialog.all().find(n => n.tagName === 'BUTTON' && n.textContent.trim() === '+ Add sort');
addSortBtn.click();
await settle();
const afterSecondSortUrl = requestedUrls.at(-1);

// Export CSV and Export JSONL (SIEM) send the exact server-wide sort + filters.
exportBtn.click();
const exportedAfterSort = exportedUrls.at(-1);
exportJsonlBtn.click();
const exportedJsonlAfterSort = exportedUrls.at(-1);

// 2. Open Saved views menu -> built-ins remain ['Default view', 'Changes only'] + saved custom view.
savedBtn.click();
const savedMenu = document.body.all().find(n => n.attrs.role === 'menu' && n.attrs['aria-label'] === 'Saved views');
const builtinGroup = savedMenu.all().find(n => n.attrs.role === 'group' && n.attrs['aria-label'] === 'Built-in');
const builtinLabels = builtinGroup.all().filter(n => n.attrs.role === 'menuitemradio').map(n => n.textContent.trim());

// Switch to Changes only preset -> server query carries non-mutation exclusion conditions.
builtinGroup.all().find(n => n.attrs.role === 'menuitemradio' && n.textContent.trim() === 'Changes only').click();
await settle();
const changesOnlyUrl = requestedUrls.at(-1);

// 3. Apply saved custom view -> restores server filters, search, multi-key sort, grouping, hidden details, wrap.
savedBtn.click();
const savedMenu2 = document.body.all().find(n => n.attrs.role === 'menu' && n.attrs['aria-label'] === 'Saved views');
savedMenu2.all().find(n => n.attrs.role === 'menuitemradio' && n.textContent.includes('Rule changes by person')).click();
await settle();
const customViewUrl = requestedUrls.at(-1);
exportBtn.click();
const customViewCsvUrl = exportedUrls.at(-1);

const feed = host.querySelector('.audit-feed');
const customViewState = {
  savedLabel: savedBtn.querySelector('.dt-tool-label').textContent.trim(),
  savedDirty: savedBtn.querySelector('.dt-dirty').textContent.trim(),
  groupLabel: groupBtn.textContent.trim(),
  groupOn: groupBtn.classList.contains('on'),
  sortOn: sortBtn.classList.contains('on'),
  sortLabel: sortBtn.attrs['aria-label'],
  viewOn: viewBtn.classList.contains('on'),
  searchValue: bar.querySelector('.dt-search').value,
  filteredVisible: !bar.querySelector('.dt-filtered').hidden,
  feedClasses: feed.className.split(/\s+/).filter(Boolean).sort(),
  copyButtonCount: feed.all().filter(n => n.classList.contains('audit-ref')).length,
};

// 4. Reset to default -> restores Day grouping, no sort, all details shown, wrap off, filters cleared.
savedBtn.click();
const savedMenu3 = document.body.all().find(n => n.attrs.role === 'menu' && n.attrs['aria-label'] === 'Saved views');
savedMenu3.all().find(n => n.attrs.role === 'menuitem' && n.textContent.trim() === 'Reset to default').click();
await settle();
const afterResetUrl = requestedUrls.at(-1);
const resetState = {
  groupLabel: groupBtn.textContent.trim(),
  groupOn: groupBtn.classList.contains('on'),
  sortOn: sortBtn.classList.contains('on'),
  viewOn: viewBtn.classList.contains('on'),
  searchValue: bar.querySelector('.dt-search').value,
  feedClasses: feed.className.split(/\s+/).filter(Boolean).sort(),
  copyButtonCount: feed.all().filter(n => n.classList.contains('audit-ref')).length,
};

console.log(JSON.stringify({
  page2Url,
  afterFirstSortUrl,
  afterSecondSortUrl,
  exportedAfterSort,
  exportedJsonlAfterSort,
  builtinLabels,
  changesOnlyUrl,
  customViewUrl,
  customViewCsvUrl,
  customViewState,
  afterResetUrl,
  resetState,
  savedViewDef,
}));
process.exit(0);
""")
    assert 'offset=100' in got['page2Url']
    assert 'offset=0' in got['afterFirstSortUrl'] and 'people=false' in got['afterFirstSortUrl']
    assert '"sort":["person","asc"]' in got['afterFirstSortUrl'] or '%22sort%22%3A%5B%22person%22%2C%22asc%22%5D' in got['afterFirstSortUrl']
    assert 'then_sort' in got['afterSecondSortUrl']
    assert 'sort' in got['exportedAfterSort'] and 'then_sort' in got['exportedAfterSort']
    assert got['exportedJsonlAfterSort'] == got['exportedAfterSort'].replace('/api/audit.csv?', '/api/audit.jsonl?', 1)
    assert got['builtinLabels'] == ['Default view', 'Changes only']
    assert 'conditions' in got['changesOnlyUrl'] and 'auth.sign_in' in got['changesOnlyUrl']
    assert 'group=rules' in got['customViewUrl'] and 'actor_id=id-02' in got['customViewUrl']
    assert 'from=2026-10-01' in got['customViewUrl'] and 'to=2026-10-31' in got['customViewUrl']
    assert 'q=rest' in got['customViewUrl'] and 'then_sort' in got['customViewUrl']
    assert 'group=rules' in got['customViewCsvUrl'] and 'then_sort' in got['customViewCsvUrl']

    cs = got['customViewState']
    assert cs['savedLabel'] == 'Rule changes by person'
    assert cs['savedDirty'] == ''
    assert cs['groupLabel'] == 'Group: Person'
    assert cs['groupOn'] is True
    assert cs['sortOn'] is True
    assert 'Person, ascending' in cs['sortLabel'] and 'Time, descending' in cs['sortLabel']
    assert cs['viewOn'] is True
    assert cs['searchValue'] == 'rest'
    assert cs['filteredVisible'] is True
    assert 'audit-dated' in cs['feedClasses'] and 'audit-wrap' in cs['feedClasses']
    assert cs['copyButtonCount'] == 0

    rs = got['resetState']
    assert got['afterResetUrl'] == '/api/audit?offset=0&people=false&'
    assert rs['groupLabel'] == 'Group: Day'
    assert rs['groupOn'] is False
    assert rs['sortOn'] is False
    assert rs['viewOn'] is False
    assert rs['searchValue'] == ''
    assert rs['feedClasses'] == ['audit-feed']
    assert rs['copyButtonCount'] == 3

    # Server Pydantic TableViewDefinition accepts the exact saved Audit view payload.
    validated = TableViewDefinition.model_validate(got['savedViewDef'])
    assert validated.group == 'person'
    assert validated.sort == ('person', 'asc')
    assert validated.then_sort == [('created_at', 'desc')]
    assert validated.hidden == ['reference']
    assert validated.wrap == ['reason']


def test_audit_grouping_view_settings_empty_sort_and_saved_view_unavailable(client_modules):
    got = _run_audit_node(client_modules, r"""
viewsFailOnce = true;
const host = el('div', { id: 'main' });
document.body.append(host);
await auditPage(host);
await settle();

const bar = host.querySelector('.dt-toolbar');
const feed = host.querySelector('.audit-feed');
const savedBtn = bar.querySelector('.dt-saved');
const groupBtn = bar.children.find(n => n.attrs['data-toolbar-slot'] === 'group');
const viewBtn = bar.children.find(n => n.attrs['data-toolbar-slot'] === 'view');

// 1. Saved views unavailable state shows cleanly on button when fetchViews fails.
const unavailableOnLoad = savedBtn.classList.contains('is-unavailable');

// 2. Group by Kind of change -> headings show categories + counts, rows show date + time, no extra server fetch.
const requestsBeforeGroup = requestedUrls.length;
groupBtn.click();
const groupDialog = document.body.all().find(n => n.attrs.role === 'dialog' && n.attrs['aria-label'] === 'Group');
groupDialog.all().find(n => n.attrs.role === 'menuitemradio' && n.textContent.trim() === 'Kind of change').click();
const kindHeadings = feed.all().filter(n => n.tagName === 'H3').map(n => n.textContent.trim());
const kindFirstTime = feed.querySelector('.audit-time').textContent.trim();
const requestsAfterKindGroup = requestedUrls.length;

// 3. No grouping -> zero headings, flat rows, date + time kept.
groupBtn.click();
const groupDialog2 = document.body.all().find(n => n.attrs.role === 'dialog' && n.attrs['aria-label'] === 'Group');
groupDialog2.all().find(n => n.attrs.role === 'menuitemradio' && n.textContent.trim() === 'No grouping').click();
const flatHeadingCount = feed.all().filter(n => n.tagName === 'H3').length;
const flatRowCount = feed.all().filter(n => n.classList.contains('audit-row')).length;

// 4. View settings: wrap full reasons + hide Time, Kind of change, Reason, Copy reference.
viewBtn.click();
const viewDialog = document.body.all().find(n => n.attrs.role === 'dialog' && n.attrs['aria-label'] === 'View settings');
const wrapSwitch = viewDialog.all().find(n => n.attrs.role === 'switch');
wrapSwitch.click();
const detailBoxes = viewDialog.all().filter(n => n.tagName === 'INPUT' && n.attrs.type === 'checkbox' && n !== wrapSwitch);
const detailLabels = detailBoxes.map(b => b.parentElement.textContent.trim());
detailBoxes[0].click(); // hide Time
detailBoxes[1].click(); // hide Kind of change
detailBoxes[2].click(); // hide Reason
detailBoxes[3].click(); // hide Copy reference
const afterHideAll = {
  viewOn: viewBtn.classList.contains('on'),
  feedClasses: feed.className.split(/\s+/).filter(Boolean).sort(),
  timeCount: feed.all().filter(n => n.classList.contains('audit-time')).length,
  kindCount: feed.all().filter(n => n.classList.contains('audit-kind')).length,
  reasonCount: feed.all().filter(n => n.tagName === 'SMALL').length,
  refCount: feed.all().filter(n => n.classList.contains('audit-ref')).length,
  requestsAfterViewSettings: requestedUrls.length,
};

// 5. Ascending time fold produces chronological range ("08:00–08:05") rather than reversed.
const ascFrag = auditFeed([defaultEvents[3], defaultEvents[2]]);
const ascTime = ascFrag.children.find(n => n.classList.contains('audit-row')).querySelector('.audit-time').textContent.trim();

// 6. Sort-only on empty audit history shows "No decisions yet" (not "Nothing matches").
nextReply = () => ({ events: [], people: samplePeople, has_more: false });
const sortBtn = bar.children.find(n => n.attrs['data-toolbar-slot'] === 'sort');
sortBtn.click();
const sortDialog = document.body.all().find(n => n.attrs.role === 'dialog' && n.attrs['aria-label'] === 'Sort');
sortDialog.all().find(n => n.attrs.role === 'menuitemradio' && n.textContent.trim() === 'Time').click();
await settle();
const emptyHeadingWithSortOnly = feed.querySelector('.empty-state')?.querySelector('h2')?.textContent.trim() || '';

console.log(JSON.stringify({
  unavailableOnLoad,
  requestsBeforeGroup,
  requestsAfterKindGroup,
  kindHeadings,
  kindFirstTime,
  flatHeadingCount,
  flatRowCount,
  detailLabels,
  afterHideAll,
  ascTime,
  emptyHeadingWithSortOnly,
}));
process.exit(0);
""")
    assert got['unavailableOnLoad'] is True
    assert got['requestsAfterKindGroup'] == got['requestsBeforeGroup']
    assert got['kindHeadings'] == ['Devices1', 'Rotas1', 'Rules1']
    assert 'Oct · ' in got['kindFirstTime']
    assert got['flatHeadingCount'] == 0
    assert got['flatRowCount'] == 3
    assert got['detailLabels'] == ['Time', 'Kind of change', 'Reason', 'Copy reference']
    assert got['afterHideAll'] == {
        'viewOn': True,
        'feedClasses': ['audit-dated', 'audit-feed', 'audit-no-kind', 'audit-no-time', 'audit-wrap'],
        'timeCount': 0,
        'kindCount': 0,
        'reasonCount': 0,
        'refCount': 0,
        'requestsAfterViewSettings': got['requestsBeforeGroup'],
    }
    assert got['ascTime'] == '08:00–08:05'
    assert got['emptyHeadingWithSortOnly'] == 'No decisions yet'


def test_audit_feed_date_labels(client_modules):
    """Audit and person History share date formats across rows and redraws, including hidden Time."""
    got = _run_audit_node(client_modules, r"""
import assert from 'node:assert/strict';
const days = Array.from({length: 100}, (_, i) => ({
  ...defaultEvents[1], id: String(i), created_at: new Date(Date.UTC(2026, 8, i + 1, 10, 15)).toISOString(),
}));
const short = new Intl.DateTimeFormat('en-GB', {day:'numeric', month:'short', timeZone:'UTC'});
const long = new Intl.DateTimeFormat('en-GB', {weekday:'long', day:'numeric', month:'long', year:'numeric', timeZone:'UTC'});
const formats = [];
Intl.DateTimeFormat = class extends Intl.DateTimeFormat {
  constructor(locale, options) {
    super(locale, options);
    if (options?.month === 'short' || options?.month === 'long') formats.push(options.month);
  }
};
const texts = (feed, selector) => feed.querySelectorAll(selector).map(n => n.textContent);
const hidden = auditFeed(days, {group:'kind', hidden:['time']});
const hiddenFormats = formats.length;
const expectedTimes = days.map(e => short.format(new Date(e.created_at)) + ' · 10:15');
for (const group of ['kind', 'person', '']) {
  const feed = auditFeed(days, {group, details:openAuditDetail});
  assert.deepEqual(texts(feed, '.audit-time'), expectedTimes);
  const refs = feed.querySelectorAll('.audit-ref').map(n => n.getAttribute('aria-label'));
  assert.equal(new Set(refs).size, days.length);
  assert.match(refs.at(-1), /#100$/);
}
for (const size of [100, 50, 1]) {
  const events = days.slice(0, size);
  assert.deepEqual(texts(auditFeed(events), '.audit-day'), events.map(e => long.format(new Date(e.created_at))));
}
auditZone = 'Europe/London';
const folded = auditFeed(['2026-03-29T00:30Z', '2026-03-29T01:30Z', '2026-03-29T23:00Z'].map(
  (created_at, i) => ({...defaultEvents[2], id:String(i), created_at})), {details:openAuditDetail});
folded.querySelector('.audit-open').click();
assert.deepEqual(texts(folded, '.audit-day'), [29, 30].map(d => long.format(Date.UTC(2026, 2, d))));
console.log(JSON.stringify({hidden: texts(hidden, '.audit-time'), hiddenFormats, formats,
  times: texts(folded, '.audit-time'), opened: openedDetails[0][0]}));
""")
    assert got['times'] == ['00:30–02:30', '00:00']
    assert got['opened'] == ['0', '1']
    assert got['hidden'] == []
    assert got['hiddenFormats'] == 0
    assert got['formats'] == ['short', 'long']


def test_audit_toolbar_state_resets_on_sign_out_and_css_stays_order_free():
    app_src = APP_TS.read_text(encoding='utf-8')
    forget_block = app_src.split('function forgetSession(', 1)[1].split('\n/**', 1)[0]
    for name in ('auditGroup', 'auditSort', 'auditThenSort', 'auditHidden', 'auditWrap'):
        assert re.search(rf'\b{name}\s*=', forget_block), f'forgetSession() must reset {name}'

    css_text = APP_CSS.read_text(encoding='utf-8')
    audit_css = css_text[css_text.index('/* Decision history feed */'):css_text.index('/* Bulk selection:')]
    assert 'order:' not in audit_css
    assert '.audit-feed.audit-wrap .audit-text small' in audit_css
    assert '.audit-day.audit-group' in audit_css


def test_audit_filter_offers_every_contract_group_and_rows_show_and_open_what_changed(client_modules):
    from packages.contracts.audit import AUDIT_GROUPS
    got = _run_audit_node(client_modules, r"""
nextReply = () => ({ events: [
  { id: 'ev-c2', kind: 'feature_flag', action: 'feature_flag.update', target_label: 'pilot', actor_id: 'id-01',
    actor_display_name: 'Staff 01', created_at: '2026-10-05T10:16:00Z', reason: 'Pilot', correlation_id: 'c2',
    detail: { changes: [{ field: 'enabled', before: false, after: true }, { field: 'seat_limit', before: null, after: 25 },
                        { field: 'plan', before: 'Basic', after: 'Team' }] } },
  { id: 'ev-c1', kind: 'feature_flag', action: 'feature_flag.update', target_label: 'pilot', actor_id: 'id-01',
    actor_display_name: 'Staff 01', created_at: '2026-10-05T10:15:00Z', reason: 'Pilot', correlation_id: 'c1',
    detail: { changes: [{ field: 'enabled', before: true, after: false }] } },
  ...defaultEvents.slice(2),
], people: samplePeople, has_more: false });
const host = el('div', { id: 'main' });
document.body.append(host);
await auditPage(host);
await settle();
const rows = host.all().filter(n => n.classList.contains('audit-row'));
for (const row of rows) row.all().find(n => n.classList.contains('audit-open')).click();
host.querySelector('.dt-toolbar').children.find(n => n.attrs['data-toolbar-slot'] === 'filter').click();
const kind = document.body.all().filter(n => n.tagName === 'SELECT')[0];
console.log(JSON.stringify({
  values: rows.map(r => r.all().filter(n => n.classList.contains('audit-value')).map(n => n.textContent)),
  openedDetails, options: kind.all().filter(n => n.tagName === 'OPTION').map(n => n.textContent),
}));
process.exit(0);
""")
    # Two changes with the same person and reason stay apart: each has its own values.
    assert got['values'] == [['Enabled from Off \u2192  to On', 'Seat limit from None \u2192  to 25', 'and 1 more'],
                             ['Enabled from On \u2192  to Off'], []]
    assert [ids for ids, _ in got['openedDetails']] == [['ev-c2'], ['ev-c1'], ['ev-3', 'ev-4']]
    assert got['options'] == ['All', *AUDIT_GROUPS.values(), 'Self-approved']
