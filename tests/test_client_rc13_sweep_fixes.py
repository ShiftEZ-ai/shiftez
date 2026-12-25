"""Compiled-client regression tests for remaining v0.1.1-rc.13 UI sweep fixes (issue 2733):
- S-01: Active calendar subscription panel states plainly in visible text that the link is shown once and
  that choosing More -> New link replaces the current link (while New link keeps same-button confirm).
- S-33: Filtered-empty dataTable offers a clear recovery button even when narrowed by search only
  (both client-side and server-side onSearch tables), while preserving Clear filters for active filters.
"""
import json
import re

from tests.test_client_app_fragments import cut, node
from tests.test_client_collection_scroll_paging import COLLECTION_DOM


def test_calendar_subscription_warns_new_link_replaces_current_and_confirms(client_modules):
    """S-01: Revisiting an active calendar subscription visibly explains that New link replaces the current link,
    keeps exact existing status lines intact, omits the hint while the fresh URL or unsubscribed intro is shown,
    and requires a second confirmation press on New link before issuing calendar_feed.create."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    fn = cut(source, r'\n(function subscriptionPanel\(visit\)\s*\{.*?\n\})\n/\*\*')
    script = f"""
{COLLECTION_DOM}
globalThis.location = {{ origin: 'https://rota.example', hash: '#insights/exports', pathname: '/' }};
globalThis.CSS = {{ escape: s => String(s) }};
Object.defineProperty(N.prototype, 'inert', {{
  get() {{ return !!this._inert; }},
  set(v) {{ this._inert = !!v; }},
  configurable: true,
}});
Object.defineProperty(N.prototype, 'isConnected', {{
  get() {{ return true; }},
  configurable: true,
}});
N.prototype.getBoundingClientRect = function () {{ return {{ width: 120, height: 32, left: 0, top: 0, right: 120, bottom: 32 }}; }};
// Honor DOM capture-phase listener precedence (armed() uses {{capture:true}} ahead of menuItem's click handler).
N.prototype.addEventListener = function (type, fn, opts) {{
  const cap = typeof opts === 'boolean' ? opts : !!opts?.capture;
  const list = (this._ev ??= {{}})[type] ??= [];
  if (cap) list.unshift(fn); else list.push(fn);
}};
N.prototype.dispatchEvent = function (ev) {{
  let stopped = false;
  ev.stopImmediatePropagation = () => {{ stopped = true; }};
  ev.stopPropagation = () => {{}};
  for (const fn of [...(this._ev?.[ev.type] || [])]) {{ if (stopped) break; fn.call(this, ev); }}
  return !ev.defaultPrevented;
}};
const ui = await import({json.dumps((client_modules / 'dom.js').as_uri())});
const {{ el, button, icon, menuItem, opens, armed, segmented, withIcon, note, whenPressEnds, formatDate, formatTime }} = ui;
const skeleton = (_k, text) => el('div', {{ class: 'loading' }}, text || '');
const DETAILS = [
  {{ value: 'generic', label: 'Generic' }},
  {{ value: 'event', label: 'Event' }},
  {{ value: 'event_date', label: 'Event and date' }},
];
const zone = () => 'UTC';
const menuSource = () => {{}};
const keepFocus = (_box, fn) => fn();
const closeOrphanPopover = () => {{}};
const closePopover = () => {{}};
const notify = () => () => {{}};
const reportError = () => {{}};
const notYet = b => {{ b.disabled = true; }};
const sessionChanged = () => false;
const feedReaderChanged = () => {{}};
class ApiError extends Error {{
  constructor(code, message, status = 400, details = {{}}) {{ super(message); this.code = code; this.status = status; this.details = details; }}
}}
let me = {{ identity_id: 'id-1', person_id: 'p-1' }};
let lateFeed = null;
let unsureFeed = null;
let feedVisit = null;
let openedMenuItems = [];
const menu = (_anchor, _label, getItems) => {{ openedMenuItems = getItems(); }};
const commands = [];
const command = async (kind, payload) => {{
  commands.push({{ kind, payload }});
  if (kind === 'calendar_feed.create') return {{ feed_id: 'feed-2', path: '/calendar/token-2.ics' }};
  return {{}};
}};
let feedReplies = [];
const request = async () => feedReplies.shift();

{fn}

const runCase = async (replies, shown = null) => {{
  feedReplies = [...replies];
  const visit = {{ page: new AbortController().signal, shown, current: () => true }};
  const panel = subscriptionPanel(visit);
  visit.panel = panel;
  await visit.draw();
  const smalls = panel.querySelectorAll('small').filter(s => s.classList.contains('muted')).map(s => s.textContent);
  return {{ panel, visit, smalls }};
}};

// 1. Active subscription revisited (no URL on screen, never fetched yet).
const activeUnused = await runCase([{{
  linked: true, person_id: 'p-1', active: true, feed_id: 'feed-1', revision: 1,
  binding_revision: 1, detail: 'generic', last_used_at: null,
}}]);

// 2. Active subscription revisited (previously fetched by a calendar app).
const activeFetched = await runCase([{{
  linked: true, person_id: 'p-1', active: true, feed_id: 'feed-1', revision: 1,
  binding_revision: 1, detail: 'generic', last_used_at: '2026-12-10T08:30:00Z',
}}]);

// 3. New link requires same-button confirm before creating a replacement link.
const moreBtn = activeFetched.panel.querySelector('[aria-label="More link actions"]');
moreBtn.click();
const newLink = openedMenuItems[0];
const labelBefore = newLink.textContent;
newLink.click();
const labelArmed = newLink.textContent;
const ariaArmed = newLink.getAttribute('aria-label');
const commandsAfterFirstClick = commands.length;
feedReplies = [{{
  linked: true, person_id: 'p-1', active: true, feed_id: 'feed-2', revision: 1,
  binding_revision: 2, detail: 'generic', last_used_at: null,
}}];
newLink.click();
await new Promise(r => setTimeout(r, 0));
const commandsAfterSecondClick = commands.map(c => c.kind);

// 4. Freshly generated link showing URL does not duplicate the replacement line.
const activeWithUrl = await runCase([{{
  linked: true, person_id: 'p-1', active: true, feed_id: 'feed-3', revision: 1,
  binding_revision: 3, detail: 'generic', last_used_at: null,
}}], {{ id: 'feed-3', path: '/calendar/token-3.ics' }});

// 5. Unsubscribed state keeps its intro without the active replacement hint.
const unsubscribed = await runCase([{{
  linked: true, person_id: 'p-1', active: false, feed_id: null, revision: null,
  binding_revision: 4, detail: 'generic', last_used_at: null,
}}]);

console.log(JSON.stringify({{
  unusedSmalls: activeUnused.smalls,
  fetchedSmalls: activeFetched.smalls,
  labelBefore,
  labelArmed,
  ariaArmed,
  commandsAfterFirstClick,
  commandsAfterSecondClick,
  withUrlSmalls: activeWithUrl.smalls,
  unsubscribedSmalls: unsubscribed.smalls,
}}));
process.exit(0);
"""
    got = node(script)
    hint = 'The link is shown once. Choosing ⋯ › New link replaces the current link and stops it working.'
    shows = '“Duty” and times'  # what the chosen detail puts in the calendar
    assert [s for s in got['unusedSmalls'] if s != shows] == ['Ready to add · No calendar request yet.', hint], got
    assert shows in got['unusedSmalls'], got
    got['fetchedSmalls'] = [s for s in got['fetchedSmalls'] if s != shows]
    assert len(got['fetchedSmalls']) == 2, got
    assert re.match(r'^Fetched by a calendar app · last ', got['fetchedSmalls'][0]), got
    assert got['fetchedSmalls'][1] == hint, got
    assert got['labelBefore'] == 'New link', got
    assert got['labelArmed'] == 'Confirm?', got
    assert got['ariaArmed'] == 'Confirm? New link', got
    assert got['commandsAfterFirstClick'] == 0, got
    assert got['commandsAfterSecondClick'] == ['calendar_feed.create'], got
    assert hint not in got['withUrlSmalls'], got
    assert any(s.startswith('Shown once.') for s in got['withUrlSmalls']), got
    assert hint not in got['unsubscribedSmalls'], got


def test_datatable_search_only_empty_state_offers_show_all_in_filtered_strip(client_modules):
    """S-33 (DESIGN.md C5): Searching a table to zero matches shows the Filtered strip with Show all as the one
    way back (client-side and server-side onSearch), restores rows and search-box focus on click without duplicating
    a button inside the empty state, preserves Clear filters when filters are active, and shows neither on a
    genuinely empty table."""
    script = f"""
{COLLECTION_DOM}
globalThis.location = {{ origin: 'https://rota.example', hash: '#system/feedback', pathname: '/' }};
globalThis.CSS = {{ escape: s => String(s) }};
Object.defineProperty(N.prototype, 'isConnected', {{
  get() {{
    let p = this;
    while (p.parentElement) p = p.parentElement;
    return p === document.body;
  }},
  configurable: true,
}});
N.prototype.focus = function () {{ document.activeElement = this; }};
N.prototype.getRootNode = function () {{ return this; }};
document.createDocumentFragment = () => new N('fragment');
const tableMod = await import({json.dumps((client_modules / 'table_view.js').as_uri())});
const {{ dataTable, clearTableViews }} = tableMod;
const allRows = [
  {{ id: 'r1', title: 'Export layout overlap', status: 'New' }},
  {{ id: 'r2', title: 'Print header spacing', status: 'Resolved' }},
];
const columns = [
  {{ key: 'title', label: 'Report', text: r => r.title, cell: r => r.title }},
  {{ key: 'status', label: 'Status', facet: r => r.status, options: ['New', 'Resolved'], cell: r => r.status }},
];
const showAllBtn = root => [...root.querySelectorAll('.dt-filtered button')].find(b => b.textContent === 'Show all');

// 1. Client-searched table narrowed by search only -> Filtered strip shows Show all, empty state stays single-purpose.
clearTableViews();
const clientTable = dataTable({{
  id: 'rc13-client-feedback',
  noun: ['report', 'reports'],
  rows: allRows,
  rowId: r => r.id,
  columns,
  empty: ['No feedback yet', ''],
}});
document.body.replaceChildren(clientTable.root);
const clientSearch = clientTable.root.querySelector('.dt-search');
clientSearch.value = 'unmatched-query';
clientSearch.dispatchEvent(new Event('input'));
const clientEmpty = clientTable.root.querySelector('.empty-state');
const clientEmptyHeading = clientEmpty?.querySelector('h2')?.textContent || '';
const clientEmptyButtons = clientEmpty ? clientEmpty.querySelectorAll('button').length : -1;
const clientStrip = clientTable.root.querySelector('.dt-filtered');
const clientStripVisible = !!clientStrip && !clientStrip.hidden;
const clientShowAll = showAllBtn(clientTable.root);
document.activeElement = document.body;
clientShowAll.click();
const clientAfterRows = clientTable.ids();
const clientSearchAfter = clientSearch.value;
const clientFocusRestored = document.activeElement === clientSearch;

// 2. Server-searched table (onSearch, like Feedback) narrowed by search only -> Show all calls onSearch('') and focuses search.
clearTableViews();
const serverRows = [...allRows];
const serverQueries = [];
let serverTable;
serverTable = dataTable({{
  id: 'rc13-server-feedback',
  noun: ['report', 'reports'],
  rows: serverRows,
  rowId: r => r.id,
  columns,
  empty: ['No feedback yet', ''],
  onSearch: q => Promise.resolve().then(() => {{
    serverQueries.push(q);
    serverRows.splice(0, serverRows.length, ...(q ? allRows.filter(r => r.title.toLowerCase().includes(q.toLowerCase())) : allRows));
    serverTable.refresh(true);
  }}),
}});
document.body.replaceChildren(serverTable.root);
const serverSearch = serverTable.root.querySelector('.dt-search');
serverSearch.value = 'zzz-none';
serverSearch.dispatchEvent(new Event('input'));
serverSearch.dispatchEvent(Object.assign(new Event('keydown'), {{ key: 'Enter' }}));
await new Promise(r => setTimeout(r, 0));
const serverEmpty = serverTable.root.querySelector('.empty-state');
const serverEmptyHeading = serverEmpty?.querySelector('h2')?.textContent || '';
const serverEmptyButtons = serverEmpty ? serverEmpty.querySelectorAll('button').length : -1;
const serverStrip = serverTable.root.querySelector('.dt-filtered');
const serverStripVisible = !!serverStrip && !serverStrip.hidden;
const serverShowAll = showAllBtn(serverTable.root);
document.activeElement = serverShowAll;
serverShowAll.click();
await new Promise(r => setTimeout(r, 0));
const serverAfterRows = serverTable.ids();
const serverFocusRestored = document.activeElement === serverSearch;

// 3. Filter-narrowed table keeps Clear filters label.
clearTableViews();
const filterTable = dataTable({{
  id: 'rc13-filter-feedback',
  noun: ['report', 'reports'],
  rows: [allRows[1]],
  rowId: r => r.id,
  columns,
  defaults: {{ filters: {{ status: ['New'] }} }},
  empty: ['No feedback yet', ''],
}});
document.body.replaceChildren(filterTable.root);
const filterClearLabel = filterTable.root.querySelector('.empty-state')?.querySelector('button')?.textContent || '';

// 4. Truly empty table shows plain empty state with no clear button or filtered strip.
clearTableViews();
const emptyTable = dataTable({{
  id: 'rc13-empty-feedback',
  noun: ['report', 'reports'],
  rows: [],
  rowId: r => r.id,
  columns,
  empty: ['No feedback yet', ''],
}});
document.body.replaceChildren(emptyTable.root);
const plainEmpty = emptyTable.root.querySelector('.empty-state');
const plainEmptyHeading = plainEmpty?.querySelector('h2')?.textContent || '';
const plainEmptyButtons = plainEmpty ? plainEmpty.querySelectorAll('button').length : -1;
const plainStripHidden = !!emptyTable.root.querySelector('.dt-filtered')?.hidden;

console.log(JSON.stringify({{
  clientEmptyHeading,
  clientEmptyButtons,
  clientStripVisible,
  clientShowAllLabel: clientShowAll?.textContent || '',
  clientAfterRows,
  clientSearchAfter,
  clientFocusRestored,
  serverEmptyHeading,
  serverEmptyButtons,
  serverStripVisible,
  serverShowAllLabel: serverShowAll?.textContent || '',
  serverQueries,
  serverAfterRows,
  serverFocusRestored,
  filterClearLabel,
  plainEmptyHeading,
  plainEmptyButtons,
  plainStripHidden,
}}));
process.exit(0);
"""
    got = node(script)
    assert got['clientEmptyHeading'] == 'No matching reports', got
    assert got['clientEmptyButtons'] == 0, got
    assert got['clientStripVisible'] is True and got['clientShowAllLabel'] == 'Show all', got
    assert got['clientAfterRows'] == ['r1', 'r2'], got
    assert got['clientSearchAfter'] == '', got
    assert got['clientFocusRestored'] is True, got
    assert got['serverEmptyHeading'] == 'No matching reports', got
    assert got['serverEmptyButtons'] == 0, got
    assert got['serverStripVisible'] is True and got['serverShowAllLabel'] == 'Show all', got
    assert got['serverQueries'] == ['zzz-none', ''], got
    assert got['serverAfterRows'] == ['r1', 'r2'], got
    assert got['serverFocusRestored'] is True, got
    assert got['filterClearLabel'] == 'Clear filters', got
    assert got['plainEmptyHeading'] == 'No feedback yet', got
    assert got['plainEmptyButtons'] == 0 and got['plainStripHidden'] is True, got
