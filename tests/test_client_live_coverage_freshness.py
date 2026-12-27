"""Deterministic unit tests for published live coverage freshness, unavailable state, and input/session binding."""
import json
import re
import subprocess
from pathlib import Path

from .test_client_app_fragments import cut

ROOT = Path(__file__).resolve().parents[1]
APP_TS = ROOT / 'apps/web/src/app.ts'


def _run_node(script: str):
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert done.returncode == 0, f'stdout:\n{done.stdout}\nstderr:\n{done.stderr}'
    return json.loads(done.stdout)


def _live_coverage_harness(client_modules) -> str:
    app_js = (client_modules / 'app.js').read_text(encoding='utf-8')
    duty_reads = cut(
        app_js,
        r'\n(const latestDuties = .*?\nasync function currentDutyReads\(paths, read\) \{.*?\n\})\n',
    )
    live_block = cut(
        app_js,
        r'\n(let publishedLive = null;\n.*?\nfunction loadLiveCoverage\(layer, retry = false\) \{.*?\n\})\n',
    )
    api_uri = json.dumps((client_modules / 'api.js').as_uri())
    dom_uri = json.dumps((client_modules / 'dom.js').as_uri())
    sched_uri = json.dumps((client_modules / 'schedule.js').as_uri())
    paper_uri = json.dumps((client_modules / 'export_render.js').as_uri())
    return f"""
class FakeNode {{
  constructor(tag = '#text', value = '') {{
    this.tagName = tag === '#text' ? '#text' : String(tag).toUpperCase();
    this.nodeType = tag === '#text' ? 3 : 1;
    this.value = value;
    this.childNodes = [];
    this.attrs = new Map();
    this.dataset = {{}};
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
  setAttribute(k, v) {{
    const s = String(v);
    this.attrs.set(k, s);
    if (k === 'class') this.className = s;
    if (k.startsWith('data-')) {{
      const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      this.dataset[camel] = s;
    }}
  }}
  getAttribute(k) {{
    if (k === 'class') return this.className || null;
    if (k.startsWith('data-')) {{
      const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      if (camel in this.dataset) return this.dataset[camel];
    }}
    return this.attrs.get(k) ?? null;
  }}
  hasAttribute(k) {{ return this.getAttribute(k) !== null; }}
  addEventListener(k, fn) {{ this.listeners.set(k, [...(this.listeners.get(k) || []), fn]); }}
  removeEventListener(k, fn) {{ this.listeners.set(k, (this.listeners.get(k) || []).filter(x => x !== fn)); }}
  click() {{ for (const fn of this.listeners.get('click') || []) fn({{ target: this, currentTarget: this, preventDefault() {{}} }}); }}
  append(...nodes) {{
    for (const n of nodes.flat()) {{
      if (n == null || n === '') continue;
      const node = typeof n === 'object' ? n : new FakeNode('#text', String(n));
      node.parentElement = this;
      this.childNodes.push(node);
    }}
  }}
  get children() {{ return this.childNodes.filter(c => c.nodeType === 1); }}
  get firstChild() {{ return this.childNodes[0] ?? null; }}
  after(...nodes) {{
    if (!this.parentElement) return;
    const i = this.parentElement.childNodes.indexOf(this);
    const items = nodes.flat().filter(n => n != null && n !== '').map(n => typeof n === 'object' ? n : new FakeNode('#text', String(n)));
    for (const n of items) n.parentElement = this.parentElement;
    this.parentElement.childNodes.splice(i + 1, 0, ...items);
  }}
  get textContent() {{
    return this.nodeType === 3 ? this.value : this.childNodes.map(c => c.textContent ?? '').join('');
  }}
  set textContent(v) {{
    this.childNodes = v === '' || v == null ? [] : [new FakeNode('#text', String(v))];
  }}
  querySelectorAll(sel) {{
    const out = [];
    const cls = sel.startsWith('.') ? sel.slice(1) : '';
    const walk = node => {{
      for (const child of node.children) {{
        if (cls ? child.classList.contains(cls) : child.tagName === sel.toUpperCase()) out.push(child);
        walk(child);
      }}
    }};
    walk(this);
    return out;
  }}
  querySelector(sel) {{ return this.querySelectorAll(sel)[0] ?? null; }}
}}
globalThis.Node = FakeNode;
globalThis.HTMLElement = FakeNode;
globalThis.Element = FakeNode;
globalThis.MutationObserver = class {{ observe() {{}} disconnect() {{}} }};
globalThis.document = {{
  body: new FakeNode('body'),
  documentElement: new FakeNode('html'),
  activeElement: null,
  createElement: tag => new FakeNode(tag),
  createElementNS: (_ns, tag) => new FakeNode(tag),
  createTextNode: text => new FakeNode('#text', String(text)),
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {{}},
  removeEventListener() {{}},
}};
globalThis.location = {{ hash: '#schedule' }};
globalThis.window = {{ addEventListener() {{}}, removeEventListener() {{}}, dispatchEvent() {{}}, setTimeout, clearTimeout }};

const api = await import({api_uri});
const dom = await import({dom_uri});
const sched = await import({sched_uri});
const {{ PUBLICATION_CHECK }} = await import({paper_uri});
const {{ ApiError, readOutcome, sessionChanged }} = api;
const {{ el, icon, unavailableNote }} = dom;
const {{ layered }} = sched;

let me = {{ identity_id: 'u1', organisation: {{ input_revision: 1, availability_revision: 1 }} }};
let session = 1;
const sessionKey = () => session;
let pageController = new AbortController();
const pageReadSignal = () => pageController.signal;
let view = 'schedule';
let workspaceId = '';
let lastScheduleLayer = null;
let redraws = 0;
const redraw = async () => {{ redraws++; }};
let requestHandler = async () => {{ throw new Error('unconfigured request'); }};
const request = (path, opts) => requestHandler(path, opts);

{duty_reads}
{live_block}

const makeLayer = (pubId, shifts, revIn = 1, revAvail = 1, startsOn = '2026-10-05', endsOn = '2026-10-12') => ({{
  sources: [{{ id: pubId, kind: 'published' }}],
  starts_on: startsOn,
  ends_on: endsOn,
  current_input_revision: revIn,
  current_availability_revision: revAvail,
  shifts: shifts.map(id => ({{ id, start: '2026-10-05T08:00:00Z', end: '2026-10-05T16:00:00Z', participants: [] }})),
  coverage: [{{ shift_id: shifts[0], status: 'ok', required: 1, scheduled: 1, available_eligible: 1 }}],
  findings: [{{ shift_id: shifts[0], severity: 'warning', code: 'HISTORICAL_NOTE', message: 'Stored publication finding' }}],
  people: {{}},
  locations: {{}},
  services: {{}},
}});
const period = {{ days: ['2026-10-05'], page: 0, has_previous: false, has_next: false, unit: 'week', label: '2026-10-05' }};
"""


def test_failed_live_coverage_preserves_historical_check_and_recovers_on_retry(client_modules):
    script = _live_coverage_harness(client_modules) + r"""
const layer = makeLayer('pub-1', ['s1']);
lastScheduleLayer = layer;
const calls = [];
let shouldFail = true;
requestHandler = async (path, opts) => {
  calls.push(path);
  if (shouldFail) throw new ApiError('SERVER_ERROR', 'The service had a problem. Try again in a moment.', 500);
  return {
    evaluation: {
      findings: [
        { shift_id: 's1', severity: 'error', code: 'UNAVAILABLE', message: 'Live leave conflict' },
        { shift_id: 's-other', severity: 'error', code: 'UNAVAILABLE', message: 'Outside window' },
      ],
      coverage: [
        { shift_id: 's1', status: 'gap', required: 1, scheduled: 1, available_eligible: 0 },
        { shift_id: 's-other', status: 'gap', required: 1, scheduled: 1, available_eligible: 0 },
      ],
    },
    input_revision: 1,
    availability_revision: 1,
  };
};

// 1. Initial load fails -> marks live coverage unavailable, triggers redraw, preserves stored check.
await loadLiveCoverage(layer);
const afterFailState = liveCoverageState(layer, true);
const shownWhileUnavailable = layered(null, layer, 'edit', period, 'UTC', afterFailState.evaluation);
const banner = liveCoverageBanner(layer, afterFailState.unavailable, true);
const retryBtn = banner.querySelectorAll('button').find(b => b.textContent === 'Retry');
const footerPill = liveCoverageFooterPill(true);

// Historical footer health pills keep counts and add "at publication" labels while skipping current operational absences.
const pills = el('div', { class: 'health-pills', role: 'group', 'aria-label': 'Rota health' },
  el('button', { type: 'button', class: 'health-pill err', 'aria-label': '1 must fix', 'data-ctip': '1 must fix' }, '1 must fix'),
  el('span', { class: 'health-pill ok', 'data-ctip': 'Was clear' }, el('span', { class: 'sr-only' }, 'Was clear')),
  el('button', { type: 'button', class: 'health-pill err', 'aria-label': '1 unavailable on duty', 'data-ctip': '1 unavailable on duty', 'data-current-operational': '' }, '1 unavailable on duty'),
);
labelHistoricalHealth(pills);
const pillAttrs = pills.children.map(c => ({
  aria: c.getAttribute('aria-label'),
  ctip: c.dataset.ctip || null,
  sr: c.querySelector('.sr-only')?.textContent || null,
}));

// 2. Subsequent non-retry draw for the same liveKey does NOT loop or re-fetch.
await loadLiveCoverage(layer);
const callsAfterRedraw = calls.length;

// 3. Clicking Retry issues a fresh request and replaces unavailable with live coverage filtered to layer shifts.
shouldFail = false;
await loadLiveCoverage(layer, true);
const afterRetryState = liveCoverageState(layer, true);
const shownAfterRetry = layered(null, layer, 'edit', period, 'UTC', afterRetryState.evaluation);

// 4. 403 refusal renders role-refused notice without a Retry button.
const deniedBanner = liveCoverageBanner(layer, new ApiError('FORBIDDEN', 'Forbidden', 403), true);

console.log(JSON.stringify({
  failHasEval: afterFailState.evaluation !== null,
  failErrorCode: afterFailState.unavailable?.code ?? null,
  redrawsAfterFail: redraws,
  storedFindingsPreserved: shownWhileUnavailable.workspace.validation.findings.map(f => f.code),
  storedCoveragePreserved: shownWhileUnavailable.workspace.validation.coverage.map(c => c.status),
  bannerClasses: [...banner.classList._set].sort(),
  bannerRole: banner.getAttribute('role'),
  bannerText: banner.textContent,
  bannerHasDataAttr: 'liveCoverageUnavailable' in banner.dataset,
  bannerHasInlineStyle: banner.hasAttribute('style'),
  retryAria: retryBtn?.getAttribute('aria-label') ?? null,
  footerPillRole: footerPill.getAttribute('role'),
  footerPillText: footerPill.textContent,
  footerPillTabIndex: footerPill.getAttribute('tabindex'),
  groupAria: pills.getAttribute('aria-label'),
  groupHistoricalAttr: 'historicalCheck' in pills.dataset,
  pillAttrs,
  callsAfterRedraw,
  callsAfterRetry: calls.length,
  retryClearedUnavailable: afterRetryState.unavailable === null,
  liveFindings: shownAfterRetry.workspace.validation.findings.map(f => f.shift_id),
  liveCoverage: shownAfterRetry.workspace.validation.coverage.map(c => [c.shift_id, c.status]),
  deniedHasRetry: deniedBanner.querySelectorAll('button').some(b => b.textContent === 'Retry'),
  deniedText: deniedBanner.textContent,
}));
"""
    got = _run_node(script)
    assert got['failHasEval'] is False
    assert got['failErrorCode'] == 'SERVER_ERROR'
    assert got['storedFindingsPreserved'] == ['HISTORICAL_NOTE']
    assert got['storedCoveragePreserved'] == ['ok']
    assert {'notice', 'warning', 'read-failed', 'read-unavailable', 'is-stale', 'is-compact'} <= set(got['bannerClasses'])
    assert got['bannerRole'] == 'status'
    assert 'Couldn’t load live coverage.' in got['bannerText']
    assert 'Showing the check from publication.' in got['bannerText']
    assert got['bannerHasDataAttr'] is True
    assert got['bannerHasInlineStyle'] is False
    assert got['retryAria'] == 'Retry loading live coverage'
    assert got['footerPillRole'] == 'status'
    assert got['footerPillText'] == 'At publication · live coverage unavailable'
    assert got['footerPillTabIndex'] is None
    assert got['groupAria'] == 'Rota health · at publication'
    assert got['groupHistoricalAttr'] is True
    assert got['pillAttrs'] == [
        {'aria': '1 must fix · at publication', 'ctip': '1 must fix · at publication', 'sr': None},
        {'aria': None, 'ctip': 'Was clear · at publication', 'sr': 'Was clear · at publication'},
        {'aria': '1 unavailable on duty', 'ctip': '1 unavailable on duty', 'sr': None},
    ]
    assert got['callsAfterRedraw'] == 1
    assert got['callsAfterRetry'] == 2
    assert got['retryClearedUnavailable'] is True
    assert got['liveFindings'] == ['s1']
    assert got['liveCoverage'] == [['s1', 'gap']]
    assert got['deniedHasRetry'] is False
    assert got['deniedText'] == 'Not available for your role.'


def test_stale_live_coverage_replies_for_old_publication_revision_or_session_are_discarded(client_modules):
    script = _live_coverage_harness(client_modules) + r"""
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
};

// Case A: Previous publication's delayed success must never clear newer publication's unavailable notice.
const layerA = makeLayer('pub-A', ['sa'], 1, 1);
const layerB = makeLayer('pub-B', ['sb'], 1, 1, '2026-10-12', '2026-10-19');
const pendingA = deferred(), startedA = deferred();
requestHandler = async (path) => {
  if (path.includes('pub-A')) { startedA.resolve(); return pendingA.promise; }
  throw new ApiError('SERVER_ERROR', 'Temporary outage.', 500);
};
lastScheduleLayer = layerA;
const loadA = loadLiveCoverage(layerA);
await startedA.promise;
lastScheduleLayer = layerB;
await loadLiveCoverage(layerB);
const redrawsBeforeLateA = redraws;
pendingA.resolve({
  evaluation: { findings: [], coverage: [{ shift_id: 'sa', status: 'ok' }] },
  input_revision: 1,
  availability_revision: 1,
});
await loadA;
const caseA = {
  stateB: { hasEval: liveCoverageState(layerB, true).evaluation !== null, err: liveCoverageState(layerB, true).unavailable?.code ?? null },
  stateA: { hasEval: liveCoverageState(layerA, true).evaluation !== null, err: liveCoverageState(layerA, true).unavailable?.code ?? null },
  extraRedraws: redraws - redrawsBeforeLateA,
};

// Case B: Previous publication's delayed failure must never overwrite newer publication's loaded live coverage.
resetLiveCoverage();
const pendingA2 = deferred(), startedA2 = deferred();
requestHandler = async (path) => {
  if (path.includes('pub-A')) { startedA2.resolve(); return pendingA2.promise; }
  return {
    evaluation: { findings: [], coverage: [{ shift_id: 'sb', status: 'ok' }] },
    input_revision: 1,
    availability_revision: 1,
  };
};
lastScheduleLayer = layerA;
const loadA2 = loadLiveCoverage(layerA);
await startedA2.promise;
lastScheduleLayer = layerB;
await loadLiveCoverage(layerB);
const redrawsBeforeLateFailA = redraws;
pendingA2.reject(new ApiError('SERVER_ERROR', 'Delayed failure.', 500));
await loadA2;
const caseB = {
  stateB: { hasEval: liveCoverageState(layerB, true).evaluation !== null, err: liveCoverageState(layerB, true).unavailable ?? null },
  extraRedraws: redraws - redrawsBeforeLateFailA,
};

// Case C: Delayed reply from an older input/availability revision is ignored after revision advances.
resetLiveCoverage();
const layerRev1 = makeLayer('pub-C', ['sc'], 1, 1);
const pendingRev1 = deferred(), startedRev1 = deferred();
requestHandler = () => { startedRev1.resolve(); return pendingRev1.promise; };
lastScheduleLayer = layerRev1;
const loadRev1 = loadLiveCoverage(layerRev1);
await startedRev1.promise;
me.organisation.availability_revision = 2;
const redrawsBeforeRev1 = redraws;
pendingRev1.resolve({
  evaluation: { findings: [], coverage: [{ shift_id: 'sc', status: 'ok' }] },
  input_revision: 1,
  availability_revision: 1,
});
await loadRev1;
const caseC = {
  publishedLive,
  extraRedraws: redraws - redrawsBeforeRev1,
};

// Case D: Server returns newer availability_revision than layer -> olderDuties redraws without storing under old key.
resetLiveCoverage();
me.organisation = { input_revision: 1, availability_revision: 1 };
dutyRevisions = latestDuties([]);
const layerOld = makeLayer('pub-D', ['sd'], 1, 1);
lastScheduleLayer = layerOld;
requestHandler = async () => ({
  evaluation: { findings: [], coverage: [{ shift_id: 'sd', status: 'gap' }] },
  input_revision: 1,
  availability_revision: 3,
});
const redrawsBeforeOlder = redraws;
await loadLiveCoverage(layerOld);
const caseD = {
  publishedLive,
  triggeredRedraw: redraws - redrawsBeforeOlder,
  observedAvailRev: dutyRevisions.current_availability_revision,
};

// Case E: Delayed reply across a session reset / account switch is discarded cleanly.
resetLiveCoverage();
me.organisation = { input_revision: 1, availability_revision: 1 };
dutyRevisions = latestDuties([]);
const layerSess = makeLayer('pub-E', ['se'], 1, 1);
lastScheduleLayer = layerSess;
const pendingSess = deferred(), startedSess = deferred();
requestHandler = () => { startedSess.resolve(); return pendingSess.promise; };
const loadSess = loadLiveCoverage(layerSess);
await startedSess.promise;
session++;
resetLiveCoverage();
dutyRevisions = latestDuties([]);
const redrawsBeforeSess = redraws;
pendingSess.reject(new ApiError('SERVER_ERROR', 'Stale session error.', 500));
await loadSess;
const caseE = {
  publishedLive,
  extraRedraws: redraws - redrawsBeforeSess,
};

// Case F: Retry triggered for an overtaken layer does not fetch for the old layer; it redraws instead.
resetLiveCoverage();
const oldLayer = makeLayer('pub-old', ['s-old'], 1, 1);
const currentLayer = makeLayer('pub-new', ['s-new'], 1, 1);
lastScheduleLayer = currentLayer;
let fetchedOld = 0;
requestHandler = async () => { fetchedOld++; throw new Error('should not fetch'); };
const redrawsBeforeOldRetry = redraws;
await loadLiveCoverage(oldLayer, true);
const caseF = {
  fetchedOld,
  triggeredRedraw: redraws - redrawsBeforeOldRetry,
};

console.log(JSON.stringify({ caseA, caseB, caseC, caseD, caseE, caseF }));
"""
    got = _run_node(script)
    assert got['caseA'] == {
        'stateB': {'hasEval': False, 'err': 'SERVER_ERROR'},
        'stateA': {'hasEval': False, 'err': None},
        'extraRedraws': 0,
    }
    assert got['caseB'] == {
        'stateB': {'hasEval': True, 'err': None},
        'extraRedraws': 0,
    }
    assert got['caseC'] == {'publishedLive': None, 'extraRedraws': 0}
    assert got['caseD'] == {'publishedLive': None, 'triggeredRedraw': 1, 'observedAvailRev': 3}
    assert got['caseE'] == {'publishedLive': None, 'extraRedraws': 0}
    assert got['caseF'] == {'fetchedOld': 0, 'triggeredRedraw': 1}


def test_navigation_abort_and_session_change_never_mark_live_coverage_unavailable(client_modules):
    script = _live_coverage_harness(client_modules) + r"""
const layer = makeLayer('pub-nav', ['sn'], 1, 1);
lastScheduleLayer = layer;

// 1. Navigating away aborts pageReadSignal -> PAGE_LEFT must NOT mark live coverage unavailable.
let markStarted;
const startedNav = new Promise(res => { markStarted = res; });
requestHandler = (_path, opts) => new Promise((_res, rej) => {
  markStarted();
  const abortErr = () => rej(new ApiError('PAGE_LEFT', 'The page that asked for this was left.', 0));
  if (opts.signal.aborted) { abortErr(); return; }
  opts.signal.addEventListener('abort', abortErr);
});
const loadNav = loadLiveCoverage(layer);
await startedNav;
pageController.abort();
await loadNav;
const afterPageLeft = {
  publishedLive,
  state: liveCoverageState(layer, true),
  redraws,
};

// 2. Returning to the page with a fresh signal loads normally (does not reuse the aborted request).
pageController = new AbortController();
let freshCalls = 0;
requestHandler = async () => {
  freshCalls++;
  return {
    evaluation: { findings: [], coverage: [{ shift_id: 'sn', status: 'ok' }] },
    input_revision: 1,
    availability_revision: 1,
  };
};
await loadLiveCoverage(layer);
const afterReturn = {
  freshCalls,
  hasEval: liveCoverageState(layer, true).evaluation !== null,
  unavailable: liveCoverageState(layer, true).unavailable,
  redraws,
};

// 3. Explicit SESSION_CHANGED rejection never marks live coverage unavailable.
resetLiveCoverage();
const redrawsBeforeSessionChanged = redraws;
requestHandler = async () => { throw new ApiError('SESSION_CHANGED', 'Your signed-in account changed.', 0); };
await loadLiveCoverage(layer);
const afterSessionChanged = {
  publishedLive,
  state: liveCoverageState(layer, true),
  extraRedraws: redraws - redrawsBeforeSessionChanged,
};

console.log(JSON.stringify({ afterPageLeft, afterReturn, afterSessionChanged }));
"""
    got = _run_node(script)
    assert got['afterPageLeft'] == {
        'publishedLive': None,
        'state': {'evaluation': None, 'unavailable': None},
        'redraws': 0,
    }
    assert got['afterReturn'] == {
        'freshCalls': 1,
        'hasEval': True,
        'unavailable': None,
        'redraws': 1,
    }
    assert got['afterSessionChanged'] == {
        'publishedLive': None,
        'state': {'evaluation': None, 'unavailable': None},
        'extraRedraws': 0,
    }


def test_app_ts_wires_live_coverage_freshness_resets_and_phone_scope():
    src = APP_TS.read_text(encoding='utf-8')
    assert '/* the stored check stays on screen */' not in src
    assert 'resetLiveCoverage();' in src
    # Reset wired in forgetSession and onSessionReset (with explicit liveChecks.clear() for the session-reset guard),
    # while forgetSchedule keeps revision-keyed liveChecks intact across unrelated pulses.
    assert not re.search(r'const forgetSchedule=\(\)=>\{[^\n]*resetLiveCoverage\(\)', src)
    assert 'lastScheduleLayer=null;resetLiveCoverage();' in src
    assert re.search(r'onSessionReset\(\(\)=>\{[^\n]*liveChecks\.clear\(\);resetLiveCoverage\(\);', src)
    # Schedule view binds live state, preserves stored check in healthPills, and respects phone scope.
    assert "viewPanel.toggleAttribute('data-live-unavailable',!!liveUnavailable);" in src
    assert 'healthPills(shownPublished,!liveUnavailable,layer.summary,absent)' in src
    assert 'liveUnavailable?labelHistoricalHealth(pills):pills' in src
    assert 'noDraft&&liveUnavailable&&!scope.hidePlanningBadges' in src
    assert '(publishedChecks||!scope.hidePlanningBadges)' in src
