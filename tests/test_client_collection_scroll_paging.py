"""Client and CSS tests for unified collection scrolling, paging, and footer counts (D-182).

Covers:
1. Bounded-frame vs page-flow scroll contract and stable scrollbar gutters across Configuration and System pages,
   eliminating nested vertical scrollbars on Configuration > Notifications > Events (>10 rows) and multi-section
   Configuration/System tables.
2. One shared pager helper (renderPager / renderMorePager on .dt-pager) across client-paged and server-paged lists.
3. Unified footer count placement (liftFooterStatus across visible tabs, single-instance Feedback refresh without
   duplicate toolbar counts, and Configuration Times of day footer count).
"""
import json
import re
import subprocess
from pathlib import Path

from tests.test_client_settings_footer import FOOTER_DOM

ROOT = Path(__file__).resolve().parents[1]
APP_CSS = ROOT / 'apps/web/public/assets/app.css'
WEB_SRC = ROOT / 'apps/web/src'


COLLECTION_DOM = FOOTER_DOM + r"""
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
N.prototype.select = function () {};
Object.defineProperty(N.prototype, 'tHead', { get() { return this.querySelector('thead'); }, configurable: true });
Object.defineProperty(N.prototype, 'rows', { get() { return this.querySelectorAll('tr'); }, configurable: true });
Object.defineProperty(N.prototype, 'cells', { get() { return this.kids.filter(k => k.tagName === 'TH' || k.tagName === 'TD'); }, configurable: true });
// Support comma-separated, [hidden], #id, and quoted [attr="val"] selectors cleanly in matches()/closest().
const _prevMatches = N.prototype.matches;
N.prototype.matches = function (sel) {
  const parts = String(sel).split(',').map(s => s.trim()).filter(Boolean);
  if (parts.length > 1) return parts.some(p => this.matches(p));
  const s = parts[0] || '';
  if (s === '[hidden]') return this.hidden;
  if (s.startsWith('#') && !/[.[\s>]/.test(s)) return this.id === s.slice(1);
  const attrEq = s.match(/^\[([a-zA-Z0-9_-]+)=["']?([^"'\]]+)["']?\]$/);
  if (attrEq) return this.getAttribute(attrEq[1]) === attrEq[2];
  return _prevMatches.call(this, s);
};
// Support comma-separated and multi-step :scope>a>b child chains (e.g. table_view.ts fitHeight).
const _prevQuery = N.prototype.querySelector;
N.prototype.querySelector = function (sel) {
  const s = String(sel).trim();
  if (s.includes(',')) {
    for (const part of s.split(',')) { const hit = this.querySelector(part); if (hit) return hit; }
    return null;
  }
  if (s.startsWith(':scope>')) {
    const steps = s.slice(7).split('>').map(x => x.trim()).filter(Boolean);
    let cur = [this];
    for (const step of steps) {
      cur = cur.flatMap(n => n.kids.filter(k => k instanceof N && k.tagName !== '#TEXT' && k.matches(step)));
    }
    return cur[0] || null;
  }
  return _prevQuery.call(this, sel);
};
// Real CSS custom-property storage on fake elements so --dt-top measurements can be asserted.
const _styleMap = new WeakMap();
const _styleOf = node => {
  let m = _styleMap.get(node);
  if (!m) { m = new Map(); _styleMap.set(node, m); }
  return m;
};
Object.defineProperty(N.prototype, 'style', {
  get() {
    const m = _styleOf(this);
    return {
      setProperty(k, v) { if (v === '' || v == null) m.delete(k); else m.set(k, String(v)); },
      removeProperty(k) { m.delete(k); },
      getPropertyValue(k) { return m.get(k) || ''; },
    };
  },
  set() {},
  configurable: true,
});
// Sync data-* attributes into dataset on setAttribute so data-scroll / data-table work like the browser DOM.
const _origSetAttribute = N.prototype.setAttribute;
N.prototype.setAttribute = function (k, v) {
  _origSetAttribute.call(this, k, v);
  if (k.startsWith('data-')) {
    const prop = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
    this.dataset[prop] = String(v);
  }
};
// Async rAF queue so recurring mount watchers (dom.ts whenPageMounts) never recurse synchronously.
const _rafQueue = [];
globalThis.requestAnimationFrame = cb => { _rafQueue.push(cb); return _rafQueue.length; };
globalThis.window.requestAnimationFrame = globalThis.requestAnimationFrame;
globalThis.flushFrames = () => { const todo = _rafQueue.splice(0, _rafQueue.length); for (const cb of todo) cb(0); };
globalThis.scrollY = 0;
globalThis.window.scrollY = 0;
globalThis.scrollX = 0;
globalThis.window.scrollX = 0;
globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
globalThis.MutationObserver = class { observe() {} disconnect() {} takeRecords() { return []; } };
globalThis.localStorage = { getItem() { return null; }, setItem() {}, removeItem() {} };
globalThis.sessionStorage = { getItem() { return null; }, setItem() {}, removeItem() {} };
"""


def _run_node(script: str):
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stdout + run.stderr
    return json.loads(run.stdout.strip().splitlines()[-1])


def test_css_bounded_frame_scroll_stable_gutter_and_no_nested_events_cap():
    css = APP_CSS.read_text(encoding='utf-8')
    css_no_comments = re.sub(r'/\*.*?\*/', '', css, flags=re.S)

    # Configuration > Notifications > Events must grow with the page: no vertical max-height cap on .dn-panel>.table-scroll.
    for selector, body in re.findall(r'([^{}]+)\{([^{}]*)\}', css_no_comments):
        if '.dn-panel>.table-scroll' in selector or '.dn-panel > .table-scroll' in selector:
            max_h = re.search(r'max-height\s*:\s*([^;]+)', body)
            assert not max_h or max_h.group(1).strip() == 'none', (selector, body)

    # Bounded-frame collection rule covers both direct and panel-carded tables, excludes [data-scroll=page], and avoids
    # scrollbar-gutter:stable on horizontally-scrollable .table-scroll (which breaks scrollLeft/more-right and steals
    # 15px from tightly-fitting desktop tables like Recurring sessions).
    framed_selector = (
        '#main:not(.page-planner) .dt:not([data-scroll=page])>.dt-body:'
        'not(.dialog *,.dock-panel *,.planner-body *,.wk-panel *,.auto-panel *)>.table-scroll,'
        '#main:not(.page-planner) .dt:not([data-scroll=page])>.panel>.dt-body:'
        'not(.dialog *,.dock-panel *,.planner-body *,.wk-panel *,.auto-panel *)>.table-scroll'
    )
    assert (
        framed_selector
        + '{max-height:max(320px,calc(100dvh - var(--dt-top,240px) - var(--status-footer-height,0px) - 44px))}'
    ) in css
    assert f'{framed_selector}{{scrollbar-gutter:stable}}' not in css

    # Configuration, tabbed System/Access/Insights pages (scoped to #main so dock panels do not shrink .shell), and
    # contained Rules pages all keep a stable scrollbar gutter.
    assert 'html:has(.config-layout){scrollbar-gutter:stable}' in css
    assert 'html:has(#main .page-tabs-wrap){scrollbar-gutter:stable}' in css
    assert '.page.page-contained{' in css and 'scrollbar-gutter:stable' in css

    # One shared pager container class (.dt-pager); bespoke .bm-pager is retired.
    assert '.dt-pager{' in css
    assert '.dt-pager:empty,.dt-pager[hidden]{display:none}' in css
    assert '.bm-pager' not in css

    # Multi-section Configuration/System dataTables opt into page-flow scrolling instead of nested scrollboxes.
    app_ts = (WEB_SRC / 'app.ts').read_text(encoding='utf-8')
    assert "id:'outbox'" in app_ts and "serverPaged:true,serverTotal:()=>total,scroll:'page'" in app_ts
    assert "id:'names',noun:['person','people'],rows:people,rowId:p=>p.id,scroll:'page'" in app_ts
    assert "id:'source-records-'+source.id" in app_ts and "pageSize:100,scroll:'page'" in app_ts
    assert "sectionHead('Notification outbox','')" in app_ts  # pager lives in .dt-pager, not sectionHead

    sched_groups = (WEB_SRC / 'scheduling_groups.ts').read_text(encoding='utf-8')
    assert "id:'scheduling-groups'" in sched_groups and "scroll:'page'" in sched_groups

    score_review = (WEB_SRC / 'score_review.ts').read_text(encoding='utf-8')
    assert "id:'score-review'" in score_review and "scroll:'page'" in score_review

    # Migrated collection pagers use the shared helpers from table_view.ts.
    for filename, helper in (
        ('app.ts', 'renderPager('),
        ('app.ts', 'renderMorePager('),
        ('feedback.ts', 'renderMorePager('),
        ('bulk_children.ts', 'renderMorePager('),
        ('requests.ts', 'renderMorePager('),
        ('governance.ts', 'renderPager('),
        ('person_profile.ts', 'renderPager('),
        ('reconciliation_panel.ts', 'renderPager('),
        ('score_check.ts', 'renderPager('),
        ('forms.ts', 'renderPager('),
        ('candidate_review.ts', 'renderPager('),
    ):
        assert helper in (WEB_SRC / filename).read_text(encoding='utf-8'), (filename, helper)
    assert 'bm-pager' not in (WEB_SRC / 'score_check.ts').read_text(encoding='utf-8')


def test_notifications_events_with_many_rows_and_page_scroll_tables_avoid_nested_cap(client_modules):
    script = COLLECTION_DOM + f"""
const DOM_URL = {json.dumps((client_modules / 'dom.js').as_uri())};
const TABLE_URL = {json.dumps((client_modules / 'table_view.js').as_uri())};
const NOTIF_URL = {json.dumps((client_modules / 'notifications.js').as_uri())};
const dom = await import(DOM_URL);
const {{dataTable, restoreTableScroll}} = await import(TABLE_URL);
const {{notificationPolicyPage}} = await import(NOTIF_URL);
const {{el, liftFooterStatus}} = dom;

const {{pageStatus}} = _installFooterShell();
const main = el('main', {{id: 'main'}});
document.body.append(main);

// 1. Configuration > Notifications with 14 events (>10 rows): renders all 14 rows in .dn-panel without nested cap
//    and lifts the footer count without duplicating it in #main.
const eventIds = Array.from({{length: 14}}, (_, i) => `event_${{String(i + 1).padStart(2, '0')}}`);
const policyEvents = Object.fromEntries(eventIds.map((id, i) => [
  id,
  {{id, label: `Notification event ${{i + 1}}`, audience: 'Staff', mandatory: i < 2, push: i < 8 ? 'on' : 'off', email: 'off'}},
]));
const eventDefaults = Object.fromEntries(eventIds.map((id, i) => [
  id,
  {{push: i < 8 ? 'on' : 'off', email: 'off', urgency: i === 0 ? 'high' : 'normal'}},
]));
globalThis.fetch = async (url) => {{
  if (String(url).endsWith('/api/me/push')) {{
    return new Response(JSON.stringify({{
      enabled: true, readiness: 'ready', policy_revision: 2, email_available: true, email_configured: true,
      public_key: 'test-key', key_id: 'k1', installations: [], unread: {{unread_total: 0}},
      preferences: {{revision: 1, events: [], event_channels: {{}}, detail: null, detail_cap: 'event', email_configured: true}},
      policy: {{push_enabled: true, lock_screen_detail: 'event', revision: 2, event_defaults: eventDefaults, events: policyEvents}},
    }}), {{status: 200, headers: {{'content-type': 'application/json'}}}});
  }}
  if (String(url).includes('/api/table-views')) {{
    return new Response(JSON.stringify({{views: []}}), {{status: 200, headers: {{'content-type': 'application/json'}}}});
  }}
  return new Response(JSON.stringify({{}}), {{status: 200, headers: {{'content-type': 'application/json'}}}});
}};

const pane = el('div', {{class: 'config-pane', 'data-kind': 'notifications'}});
main.append(pane);
await notificationPolicyPage(pane, 'dept-1', () => {{}});
liftFooterStatus(main);
const eventRows = pane.querySelector('tbody').children.length;
const notifFooter = pageStatus.textContent.trim();
const notifInlineFooterCount = main.querySelectorAll('.footer-status').length;

// 2. dataTable scroll:'page' vs default scroll:'frame': page-flow skips --dt-top; frame-bounded publishes --dt-top.
const sampleRows = Array.from({{length: 15}}, (_, i) => ({{
  id: `p-${{i + 1}}`,
  name: `Staff ${{String(i + 1).padStart(2, '0')}}`,
}}));
const pageFlowTable = dataTable({{
  id: 'outbox-test',
  noun: ['event', 'events'],
  rows: sampleRows,
  rowId: r => r.id,
  scroll: 'page',
  columns: [{{key: 'name', label: 'Name', text: r => r.name, cell: r => r.name}}],
}});
const frameTable = dataTable({{
  id: 'catalogue-test',
  noun: ['item', 'items'],
  rows: sampleRows,
  rowId: r => r.id,
  columns: [{{key: 'name', label: 'Name', text: r => r.name, cell: r => r.name}}],
}});
const cardedFrameTable = dataTable({{
  id: 'workload-card-test',
  noun: ['person', 'people'],
  rows: sampleRows,
  rowId: r => r.id,
  panel: true,
  columns: [{{key: 'name', label: 'Name', text: r => r.name, cell: r => r.name}}],
}});
const cardedPageTable = dataTable({{
  id: 'page-card-test',
  noun: ['item', 'items'],
  rows: sampleRows,
  rowId: r => r.id,
  panel: true,
  scroll: 'page',
  columns: [{{key: 'name', label: 'Name', text: r => r.name, cell: r => r.name}}],
}});
main.replaceChildren(pageFlowTable.root, frameTable.root, cardedFrameTable.root, cardedPageTable.root);
pageFlowTable.root.querySelector('.table-scroll').getBoundingClientRect = () => ({{left: 0, top: 420, right: 900, bottom: 800, width: 900, height: 380}});
frameTable.root.querySelector('.table-scroll').getBoundingClientRect = () => ({{left: 0, top: 180, right: 900, bottom: 800, width: 900, height: 620}});
cardedFrameTable.root.querySelector('.table-scroll').getBoundingClientRect = () => ({{left: 0, top: 220, right: 900, bottom: 800, width: 900, height: 580}});
cardedPageTable.root.querySelector('.table-scroll').getBoundingClientRect = () => ({{left: 0, top: 480, right: 900, bottom: 800, width: 900, height: 320}});
restoreTableScroll(main);
flushFrames();

console.log(JSON.stringify({{
  eventRows,
  notifFooter,
  notifInlineFooterCount,
  pageFlowAttr: pageFlowTable.root.dataset.scroll || '',
  pageFlowDtTop: pageFlowTable.root.style.getPropertyValue('--dt-top') || '',
  frameAttr: frameTable.root.dataset.scroll || '',
  frameDtTop: frameTable.root.style.getPropertyValue('--dt-top') || '',
  cardedFrameHasPanelBody: Boolean(cardedFrameTable.root.querySelector(':scope>.panel>.dt-body>.table-scroll')),
  cardedFrameAttr: cardedFrameTable.root.dataset.scroll || '',
  cardedFrameDtTop: cardedFrameTable.root.style.getPropertyValue('--dt-top') || '',
  cardedPageAttr: cardedPageTable.root.dataset.scroll || '',
  cardedPageDtTop: cardedPageTable.root.style.getPropertyValue('--dt-top') || '',
}}));
"""
    got = _run_node(script)
    assert got['eventRows'] == 14
    assert got['notifFooter'] == '8 of 14 on'
    assert got['notifInlineFooterCount'] == 0
    assert got['pageFlowAttr'] == 'page'
    assert got['pageFlowDtTop'] == ''
    assert got['frameAttr'] == ''
    assert got['frameDtTop'] == '180px'
    assert got['cardedFrameHasPanelBody'] is True
    assert got['cardedFrameAttr'] == ''
    assert got['cardedFrameDtTop'] == '220px'
    assert got['cardedPageAttr'] == 'page'
    assert got['cardedPageDtTop'] == ''


def test_shared_pager_helper_for_paged_and_progressive_collections(client_modules):
    script = COLLECTION_DOM + f"""
const DOM_URL = {json.dumps((client_modules / 'dom.js').as_uri())};
const TABLE_URL = {json.dumps((client_modules / 'table_view.js').as_uri())};
const {{el}} = await import(DOM_URL);
const {{dataTable, renderPager, renderMorePager}} = await import(TABLE_URL);

globalThis.fetch = async () => new Response(JSON.stringify({{views: []}}), {{status: 200, headers: {{'content-type': 'application/json'}}}});

const events = [];

// 1. Icon pager (Operations / Audit / dataTable): hidden on single page, active on multi-page.
const iconHost = el('div');
renderPager(iconHost, {{
  status: '1–10 of 10',
  hasPrevious: false,
  hasNext: false,
  prevLabel: 'Previous events',
  nextLabel: 'Next events',
  onPrevious: () => events.push('prev-icon'),
  onNext: () => events.push('next-icon'),
}});
const singlePageEmpty = iconHost.children.length === 0 && iconHost.classList.contains('dt-pager');

renderPager(iconHost, {{
  status: '1–100 of 148',
  hasPrevious: false,
  hasNext: true,
  prevLabel: 'Previous events',
  nextLabel: 'Next events',
  onPrevious: () => events.push('prev-icon'),
  onNext: () => events.push('next-icon'),
}});
const iconButtons = iconHost.querySelectorAll('button');
const iconPrevDisabled = iconButtons[0].disabled;
const iconNextDisabled = iconButtons[1].disabled;
const iconLabels = iconButtons.map(b => b.getAttribute('aria-label'));
const iconText = iconHost.textContent.trim();
iconButtons[1].click();

// 2. Button pager (History / Reconciliation / Review routes): loading disables both; PAGE_WHY explains disabled edges.
const btnHost = el('div');
renderPager(btnHost, {{
  style: 'button',
  status: '1–50',
  statusRole: true,
  prevLabel: 'Newer',
  nextLabel: 'Older',
  hasPrevious: false,
  hasNext: true,
  onPrevious: () => events.push('prev-btn'),
  onNext: () => events.push('next-btn'),
}});
const btnButtons = btnHost.querySelectorAll('button');
const btnPrevDisabled = btnButtons[0].disabled;
const btnNextDisabled = btnButtons[1].disabled;
const btnStatusRole = btnHost.querySelector('span[role="status"]')?.textContent || '';
btnButtons[1].click();

renderPager(btnHost, {{
  style: 'button',
  status: '1–50',
  prevLabel: 'Newer',
  nextLabel: 'Older',
  hasPrevious: true,
  hasNext: true,
  loading: true,
  onPrevious: () => {{}},
  onNext: () => {{}},
}});
const loadingDisabledAll = btnHost.querySelectorAll('button').every(b => b.disabled);

// 3. Progressive Show more pager (Feedback / Requests / Bulk children / Inbox).
const moreHost = el('div', {{class: 'fb-more'}});
renderMorePager(moreHost, {{show: true, status: 'Showing 50 of 120', label: 'Show 50 more', onMore: () => events.push('more')}});
const moreHasClass = moreHost.classList.contains('dt-pager') && moreHost.classList.contains('fb-more');
const moreVisible = !moreHost.hidden;
const moreText = moreHost.textContent.trim();
moreHost.querySelector('button').click();

renderMorePager(moreHost, {{show: false, status: 'Showing 120 of 120', label: 'Show 0 more', onMore: () => {{}}}});
const moreCleared = moreHost.hidden && moreHost.children.length === 0;

// 4. Client-paged dataTable renders through the same .dt-pager contract.
const rows = Array.from({{length: 12}}, (_, i) => ({{id: `r-${{i + 1}}`, name: `Staff ${{String(i + 1).padStart(2, '0')}}`}}));
const dt = dataTable({{
  id: 'pager-client-test',
  noun: ['person', 'people'],
  rows,
  rowId: r => r.id,
  pageSize: 5,
  columns: [{{key: 'name', label: 'Name', text: r => r.name, cell: r => r.name}}],
}});
const dtPagerBefore = dt.root.querySelector('.dt-pager').textContent.trim();
dt.root.querySelector('.dt-pager').querySelectorAll('button')[1].click();
const dtPagerAfter = dt.root.querySelector('.dt-pager').textContent.trim();

console.log(JSON.stringify({{
  singlePageEmpty,
  iconPrevDisabled,
  iconNextDisabled,
  iconLabels,
  iconText,
  btnPrevDisabled,
  btnNextDisabled,
  btnStatusRole,
  loadingDisabledAll,
  moreHasClass,
  moreVisible,
  moreText,
  moreCleared,
  dtPagerBefore,
  dtPagerAfter,
  events,
}}));
"""
    got = _run_node(script)
    assert got['singlePageEmpty'] is True
    assert got['iconPrevDisabled'] is True
    assert got['iconNextDisabled'] is False
    assert got['iconLabels'] == ['Previous events', 'Next events']
    assert got['iconText'] == '1–100 of 148'
    assert got['btnPrevDisabled'] is True
    assert got['btnNextDisabled'] is False
    assert got['btnStatusRole'] == '1–50'
    assert got['loadingDisabledAll'] is True
    assert got['moreHasClass'] is True
    assert got['moreVisible'] is True
    assert 'Showing 50 of 120' in got['moreText'] and 'Show 50 more' in got['moreText']
    assert got['moreCleared'] is True
    assert got['dtPagerBefore'] == 'Page 1 of 3'
    assert got['dtPagerAfter'] == 'Page 2 of 3'
    assert got['events'] == ['next-icon', 'next-btn', 'more']


def test_tabbed_collection_footer_lift_feedback_refresh_and_config_counts(client_modules):
    script = COLLECTION_DOM + f"""
const DOM_URL = {json.dumps((client_modules / 'dom.js').as_uri())};
const TABLE_URL = {json.dumps((client_modules / 'table_view.js').as_uri())};
const FEEDBACK_URL = {json.dumps((client_modules / 'feedback.js').as_uri())};
const TOD_URL = {json.dumps((client_modules / 'times_of_day.js').as_uri())};
const {{el, tabs, footerStatus, liftFooterStatus}} = await import(DOM_URL);
const {{dataTable}} = await import(TABLE_URL);
const {{feedbackPage, installFeedback}} = await import(FEEDBACK_URL);
const {{timesOfDayPage}} = await import(TOD_URL);

const {{pageStatus}} = _installFooterShell();
const main = el('main', {{id: 'main'}});
document.body.append(main);

// 1. Tabbed page with two dataTables (e.g. System > Imports): only the active tab's .dt-count lifts into the footer
//    alongside the page's own footerStatus, and switching tabs swaps the lifted count cleanly without duplicates.
let fetchReply = {{views: []}};
globalThis.fetch = async (url) => {{
  const s = String(url);
  if (s.includes('/api/table-views')) {{
    return new Response(JSON.stringify({{views: []}}), {{status: 200, headers: {{'content-type': 'application/json'}}}});
  }}
  if (s.includes('/api/feedback?')) {{
    return new Response(JSON.stringify(fetchReply), {{status: 200, headers: {{'content-type': 'application/json'}}}});
  }}
  return new Response(JSON.stringify({{}}), {{status: 200, headers: {{'content-type': 'application/json'}}}});
}};

const staffTable = dataTable({{
  id: 'tab-staff-imports',
  noun: ['staff import', 'staff imports'],
  rows: [{{id: 's1', name: 'Staff 01'}}, {{id: 's2', name: 'Staff 02'}}],
  rowId: r => r.id,
  columns: [{{key: 'name', label: 'Name', text: r => r.name, cell: r => r.name}}],
}});
const sessionTable = dataTable({{
  id: 'tab-session-imports',
  noun: ['import', 'imports'],
  rows: [{{id: 'i1', name: 'Batch A'}}, {{id: 'i2', name: 'Batch B'}}, {{id: 'i3', name: 'Batch C'}}],
  rowId: r => r.id,
  columns: [{{key: 'name', label: 'Name', text: r => r.name, cell: r => r.name}}],
}});
const tabWrap = tabs('Imports', [
  ['staff', 'Staff', () => staffTable.root],
  ['sessions', 'Rota sessions', () => sessionTable.root],
], 'staff');
main.replaceChildren(footerStatus(el('span', {{class: 'muted'}}, 'No import waiting for review')), tabWrap);
liftFooterStatus(main);
const tab1Footer = pageStatus.textContent.trim();
const tab1VisibleMainCounts = main.querySelectorAll('.dt-count').filter(n => !n.closest('[hidden]')).length;

// Switch to second tab -> staff count returns to hidden tab, sessions count lifts into footer.
tabWrap.querySelectorAll('[role="tab"]')[1].click();
const tab2Footer = pageStatus.textContent.trim();
const tab2VisibleMainCounts = main.querySelectorAll('.dt-count').filter(n => !n.closest('[hidden]')).length;

// 2. System > Feedback: keeping one dataTable across Show more updates footer count in place with zero duplicate toolbar counts.
installFeedback({{
  zone: () => 'UTC',
  pageLabel: r => r || 'Home',
  open: () => {{}},
  me: () => ({{identity_id: 'id-1', roles: ['admin'], department: {{id: 'd-1', name: 'Dept'}}, organisation: {{timezone: 'UTC'}}}}),
  pageInfo: () => ({{route: '#system/feedback', page: 'System', filters: {{}}}}),
}});
const fbRow = n => ({{
  id: `fb-${{n}}`, revision: 1, kind: 'bug', status: 'new', message: `Report ${{n}}`, expected: '',
  route: '#configuration/notifications', occurrences: 1, has_screenshot: false, created_at: '2026-10-04T09:00:00Z',
  reporter_name: `Staff ${{String(n).padStart(2, '0')}}`, app_version: '0.1.0',
}});
fetchReply = {{rows: [fbRow(1), fbRow(2)], total: 3}};
const fbPane = el('div');
main.replaceChildren(fbPane);
await feedbackPage(fbPane, {{mine: false, query: new URLSearchParams(), triage: false, github: false}});
liftFooterStatus(main);
const fbFooterInitial = pageStatus.textContent.trim();
const fbInlineCountsBefore = fbPane.querySelectorAll('.dt-count').length;
const fbMoreBefore = fbPane.querySelector('.fb-more').textContent.trim();

fetchReply = {{rows: [fbRow(3)], total: 3}};
fbPane.querySelector('.fb-more').querySelector('button').click();
await new Promise(r => setTimeout(r, 10));
const fbFooterAfterMore = pageStatus.textContent.trim();
const fbInlineCountsAfterMore = fbPane.querySelectorAll('.dt-count').length;
const fbMoreAfterCleared = fbPane.querySelector('.fb-more').hidden && fbPane.querySelector('.fb-more').children.length === 0;

// 3. Configuration > Times of day: screen count sits in the footer and updates live on Add time of day.
const todPane = el('div');
main.replaceChildren(todPane);
timesOfDayPage(todPane, {{
  department: {{id: 'd-1', revision: 1, display_settings: {{}}}},
  saved: async () => {{}},
  reload: () => {{}},
  discard: () => {{}},
  setLeave: () => {{}},
}});
liftFooterStatus(main);
const todFooterInitial = pageStatus.textContent.trim();
todPane.querySelectorAll('button').find(b => b.textContent.trim() === 'Add time of day').click();
const todFooterAfterAdd = pageStatus.textContent.trim();

console.log(JSON.stringify({{
  tab1Footer,
  tab1VisibleMainCounts,
  tab2Footer,
  tab2VisibleMainCounts,
  fbFooterInitial,
  fbInlineCountsBefore,
  fbMoreBefore,
  fbFooterAfterMore,
  fbInlineCountsAfterMore,
  fbMoreAfterCleared,
  todFooterInitial,
  todFooterAfterAdd,
}}));
"""
    got = _run_node(script)
    assert got['tab1Footer'] == '2 staff importsNo import waiting for review'
    assert got['tab1VisibleMainCounts'] == 0
    assert got['tab2Footer'] == '3 importsNo import waiting for review'
    assert got['tab2VisibleMainCounts'] == 0
    assert got['fbFooterInitial'] == '3 reports'
    assert got['fbInlineCountsBefore'] == 0
    assert got['fbMoreBefore'] == 'Show 1 more'
    assert got['fbFooterAfterMore'] == '3 reports'
    assert got['fbInlineCountsAfterMore'] == 0
    assert got['fbMoreAfterCleared'] is True
    assert re.match(r'^\d+ times of day$', got['todFooterInitial'])
    initial_n = int(got['todFooterInitial'].split()[0])
    assert got['todFooterAfterAdd'] == f'{initial_n + 1} times of day'
