"""Unit tests for the Fix list gate check-status model (`summaryGateCheck`, `fixGate`, `fixPanelNodes`)
from the real compiled TypeScript modules in Node."""
import json
import re
import subprocess

import pytest

from tests.test_client_toast_save import FAKE_DOM

GATE_DOM = FAKE_DOM + r"""
for (const k of ['HTMLButtonElement', 'HTMLElement', 'HTMLLIElement', 'HTMLSpanElement']) {
  globalThis[k] = class extends N {};
}
globalThis.CSS = {escape: s => s};
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, matchMedia: () => ({matches: false, addEventListener() {}}),
  innerWidth: 1440, innerHeight: 900, scrollY: 0,
});
globalThis.localStorage = {getItem: () => null, setItem() {}, removeItem() {}};
globalThis.ResizeObserver = class { observe() {} disconnect() {} };
document.documentElement = Object.assign(document.createElement('html'), {clientWidth: 1440, clientHeight: 900});
N.prototype.getClientRects = () => [];
const settle = async () => { for (let i = 0; i < 10; i++) await new Promise(r => setImmediate(r)); };
const inspect = gate => {
  const spinners = gate.querySelectorAll('.spinner').length;
  const checking = gate.querySelector('.fix-checking');
  const warn = gate.querySelector('.fix-check-warn');
  const retry = gate.querySelector('.fix-check-again');
  return {
    cls: gate.className,
    text: gate.textContent,
    spinners,
    checkingState: checking?.attrs?.['data-check-state'] ?? null,
    checkingText: checking?.textContent ?? null,
    warnState: warn?.attrs?.['data-check-state'] ?? null,
    warnText: warn?.textContent ?? null,
    warnDescribedBy: warn?.attrs?.['aria-describedby'] ?? null,
    hasRetry: !!retry,
    retryText: retry?.textContent ?? null,
    retryDisabled: retry ? !!retry.disabled : null,
    retryBusy: retry?.attrs?.['aria-busy'] ?? null,
  };
};
"""


def run_node(client_modules, body):
    script = (
        GATE_DOM
        + f"const r = await import({json.dumps((client_modules / 'rule_check_api.js').as_uri())});"
        + f"const f = await import({json.dumps((client_modules / 'fix_list.js').as_uri())});"
        + "const out = {};"
        + body
        + "console.log(JSON.stringify(out));process.exit(0);"
    )
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_summary_gate_check_classifies_waiting_running_unstarted_stopped_stale_and_idle(client_modules):
    out = run_node(client_modules, r"""
const now = Date.parse('2026-10-04T12:00:00Z');
const live = {worker_liveness: 'running', worker_heartbeat_max_age_seconds: 180};
const down = {worker_liveness: 'not_responding', worker_heartbeat_max_age_seconds: 180};
const ago = s => new Date(now - s * 1000).toISOString();

out.waiting = r.summaryGateCheck({checking: true, check_status: 'queued', check_queued_at: ago(30)}, {worker: live, now});
out.running = r.summaryGateCheck({checking: true, check_status: 'running', check_queued_at: ago(300)}, {worker: down, now});
out.unstartedBound = r.summaryGateCheck({checking: true, check_status: 'queued', check_queued_at: ago(180)}, {worker: live, now});
out.unstartedDown = r.summaryGateCheck({checking: true, check_status: 'queued', check_queued_at: ago(5)}, {worker: down, now});
out.unstartedNoStatus = r.summaryGateCheck({checking: true, check_status: null}, {now});
out.stoppedFailed = r.summaryGateCheck({checking: false, check_status: 'failed', checked_at: ago(600), check_queued_at: ago(60)}, {current: false, now});
out.stoppedFailedWhileFlagged = r.summaryGateCheck({checking: true, check_status: 'failed'}, {now});
out.stoppedCancelledNotCurrent = r.summaryGateCheck({checking: false, check_status: 'cancelled'}, {current: false, now});
out.cancelledCurrent = r.summaryGateCheck({checking: false, check_status: 'cancelled', checked_at: ago(60)}, {current: true, now});
out.supersededFailed = r.summaryGateCheck({checking: false, check_status: 'failed', checked_at: ago(10), check_queued_at: ago(60)}, {current: true, now});
out.stale = r.summaryGateCheck({checking: false, checked_at: ago(60)}, {current: false, now});
out.neverChecked = r.summaryGateCheck({checking: false, checked_at: null}, {checked: false, current: false, now});
out.idle = r.summaryGateCheck({checking: false, check_status: 'succeeded', checked_at: ago(60)}, {current: true, now});
out.liveRefused = r.summaryGateCheck({checking: false}, {live: {stopped: true, refused: true, describedBy: r.CHECK_STOPPED_WHY}});
out.liveManual = r.summaryGateCheck({checking: false, check_status: 'failed'}, {live: {manual: true}});
out.liveCancelled = r.summaryGateCheck({checking: false}, {live: {cancelled: true}});
""")
    assert out['waiting'] == {'kind': 'waiting', 'words': 'Waiting to check'}
    assert out['running'] == {'kind': 'running', 'words': 'Checking the rota'}
    assert out['unstartedBound'] == {'kind': 'unstarted', 'words': "Check hasn't started"}
    assert out['unstartedDown'] == {'kind': 'unstarted', 'words': "Check hasn't started"}
    assert out['unstartedNoStatus'] == {'kind': 'unstarted', 'words': "Check hasn't started"}
    assert out['stoppedFailed'] == {'kind': 'stopped', 'words': 'Check stopped'}
    assert out['stoppedFailedWhileFlagged'] == {'kind': 'stopped', 'words': 'Check stopped'}
    assert out['stoppedCancelledNotCurrent'] == {'kind': 'stopped', 'words': 'Check stopped'}
    assert out['cancelledCurrent'] == {'kind': 'idle', 'words': ''}
    assert out['supersededFailed'] == {'kind': 'idle', 'words': ''}
    assert out['stale'] == {'kind': 'stale', 'words': 'Needs a check'}
    assert out['neverChecked'] == {'kind': 'stale', 'words': 'Not checked'}
    assert out['idle'] == {'kind': 'idle', 'words': ''}
    assert out['liveRefused'] == {'kind': 'stopped', 'words': 'Check stopped', 'refused': True, 'describedBy': 'check-stopped-why'}
    assert out['liveManual'] == {'kind': 'running', 'words': 'Checking the rota', 'running': True}
    assert out['liveCancelled'] == {'kind': 'stale', 'words': 'Not checked'}


def test_fix_gate_renders_spinner_only_when_waiting_or_running_and_handles_check_again(client_modules):
    out = run_node(client_modules, r"""
const base = {must: 2, could: 1, places_filled: 4, places_total: 6, places_open: 2, checks_must: 2, checks_could: 1,
  fairness_checks: 0, acknowledged: 0, submit_blocked: true, checked_at: '2026-10-04T09:00:00Z'};

out.waiting = inspect(f.fixGate({...base, checking: true, check_status: 'queued'}));
out.running = inspect(f.fixGate({...base, checking: true, check_status: 'running'}));
out.unstartedNoStatus = inspect(f.fixGate({...base, checking: true, check_status: null}));
out.stoppedWithRetry = inspect(f.fixGate({...base, checking: false, check_status: 'failed'}, undefined, undefined, 'submit',
  {kind: 'stopped', words: 'Check stopped', checkAgain: () => {}}));
out.stoppedNonCoordinator = inspect(f.fixGate({...base, checking: false, check_status: 'failed'}, undefined, undefined, 'submit',
  {kind: 'stopped', words: 'Check stopped'}));
out.stoppedRefused = inspect(f.fixGate({...base, checking: false, check_status: 'failed'}, undefined, undefined, 'submit',
  {kind: 'stopped', words: 'Check stopped', refused: true, describedBy: r.CHECK_STOPPED_WHY, checkAgain: () => {}}));
out.clearButWarn = inspect(f.fixGate({...base, must: 0, submit_blocked: false}, undefined, undefined, 'submit',
  {kind: 'unstarted', words: r.CHECK_NOT_STARTED, checkAgain: () => {}}));
out.kinds = ['idle', 'waiting', 'running', 'results', 'unstarted', 'stopped', 'stale', 'results-failed'].map(k => [r.gateBusy(k), r.gateWarns(k)]);
// One rule for the footer, the Fix list and Year; an amendment's own changes are what its health was counted for.
out.holds = [{workspace: {validation_current: true}}, {workspace: {base_publication_id: 'p1'}, health: {fresh: true}},
  {workspace: {validation_current: false}, health: {fresh: true}}, {workspace: {base_publication_id: 'p1'}, health: {fresh: false}},
  {workspace: null}, null, undefined].map(d => r.checkHolds(d));
out.clearButRunning = ['running', 'queued'].map(check_status => inspect(f.fixGate({...base, must: 0, submit_blocked: false, checking: true, check_status})));
out.runningDisablesButton = inspect(f.fixGate(base, undefined, undefined, 'submit',
  {kind: 'stopped', words: 'Check stopped', running: true, checkAgain: () => {}}));

// Clicking Check again disables the button while pending and blocks duplicate clicks.
let calls = 0, release;
const gate = f.fixGate(base, undefined, undefined, 'submit', {
  kind: 'unstarted', words: r.CHECK_NOT_STARTED,
  checkAgain: () => { calls++; return new Promise(res => { release = res; }); },
});
document.body.appendChild(gate);
const btn = gate.querySelector('.fix-check-again');
btn.click();
btn.click();
out.during = {calls, disabled: !!btn.disabled, busy: btn.attrs['aria-busy']};
release();
await settle();
out.after = {calls, disabled: !!btn.disabled, busy: btn.attrs['aria-busy'] ?? null};
""")
    assert out['waiting']['spinners'] == 1
    assert out['waiting']['checkingState'] == 'waiting'
    assert out['waiting']['checkingText'] == 'Waiting to check'
    assert out['waiting']['warnState'] is None and not out['waiting']['hasRetry']

    assert out['running']['spinners'] == 1
    assert out['running']['checkingState'] == 'running'
    assert out['running']['checkingText'] == 'Checking the rota'
    assert out['running']['warnState'] is None and not out['running']['hasRetry']

    assert out['unstartedNoStatus']['spinners'] == 0
    assert out['unstartedNoStatus']['warnState'] == 'unstarted'
    assert out['unstartedNoStatus']['warnText'] == "Check hasn't started"

    assert out['stoppedWithRetry']['spinners'] == 0
    assert out['stoppedWithRetry']['warnState'] == 'stopped'
    assert out['stoppedWithRetry']['warnText'] == 'Check stopped'
    assert out['stoppedWithRetry']['hasRetry'] and out['stoppedWithRetry']['retryText'] == 'Check again'
    assert out['stoppedWithRetry']['retryDisabled'] is False

    assert out['stoppedNonCoordinator']['spinners'] == 0
    assert out['stoppedNonCoordinator']['warnState'] == 'stopped'
    assert not out['stoppedNonCoordinator']['hasRetry']

    assert out['stoppedRefused']['spinners'] == 0
    assert out['stoppedRefused']['warnState'] == 'stopped'
    assert out['stoppedRefused']['warnDescribedBy'] == 'check-stopped-why'
    assert not out['stoppedRefused']['hasRetry']

    assert 'warn' in out['clearButWarn']['cls'].split()
    assert 'ok' not in out['clearButWarn']['cls'].split()
    assert 'Nothing' not in out['clearButWarn']['text'] and 'filled' not in out['clearButWarn']['text']
    assert out['kinds'] == [[False, False], *[[True, False]] * 3, *[[False, True]] * 4]  # [busy, warns]: every kind is one or idle
    assert out['holds'] == [True, True, False, False, False, False, False]
    assert out['clearButWarn']['spinners'] == 0 and out['clearButWarn']['hasRetry']

    # A check still running says nothing yet: no tick, no "Nothing must be fixed", no "4 of 6 places filled" of the last one.
    for waits, words in zip(out['clearButRunning'], ('Checking the rota', 'Waiting to check')):
        assert 'ok' not in waits['cls'].split() and waits['spinners'] == 1
        assert words in waits['text'] and 'Nothing' not in waits['text'] and 'filled' not in waits['text']

    assert out['runningDisablesButton']['retryDisabled'] is True
    assert out['runningDisablesButton']['retryBusy'] == 'true'

    assert out['during'] == {'calls': 1, 'disabled': True, 'busy': 'true'}
    assert out['after'] == {'calls': 1, 'disabled': False, 'busy': None}


def test_terminal_check_duration_requires_both_worker_timestamps(client_modules):
    out = run_node(client_modules, r"""
const base = {must: 1, checking: false, check_status: 'failed', check_queued_at: '2026-10-04T08:00:00Z',
  check_started_at: '2026-10-04T11:00:00+02:00', check_completed_at: '2026-10-04T09:02:03Z'};
const gate = patch => inspect(f.fixGate({...base, ...patch})).text;
out.failed = gate({});
out.finished = gate({check_status: 'succeeded'});
out.refusal = gate({check_started_at: null});
out.unknown = [gate({check_completed_at: null}), gate({check_completed_at: 'invalid'}),
  gate({check_started_at: 'invalid'}), gate({check_started_at: '2026-10-04T10:00:00Z'}),
  gate({check_status: 'running', checking: true}), gate({check_status: 'cancelled'})];
out.superseded = gate({check_status: 'succeeded', checked_at: '2026-10-04T09:03:00Z'});
out.instant = gate({check_started_at: base.check_completed_at});
""")
    assert 'Check stopped · 4 Oct 2026 09:02 · ran for 2 min 3 s' in out['failed']
    assert 'Finished 4 Oct 2026 09:02 · ran for 2 min 3 s' in out['finished']
    assert 'Check stopped · 4 Oct 2026 09:02' in out['refusal']
    assert 'ran for 0 s' in out['instant']
    for line in [out['refusal'], out['superseded'], *out['unknown']]:
        assert 'ran for' not in line and 'NaN' not in line


def test_fix_panel_nodes_and_fix_gate_share_the_exact_same_gate_state(client_modules):
    out = run_node(client_modules, r"""
const summary = {must: 1, could: 0, checking: false, check_status: 'failed', places_filled: 2, places_total: 3,
  places_open: 1, checks_must: 1, checks_could: 0, fairness_checks: 0, acknowledged: 0, submit_blocked: true,
  checked_at: '2026-10-04T09:00:00Z'};
const list = {workspace_id: 'w1', revision: 1, fingerprint: 'fp', summary, causes: []};
const check = {kind: 'stopped', words: 'Check stopped', checkAgain: () => {}};
const panelGate = f.fixPanelNodes(list, {check: () => check}, 'submit')[0];
const directGate = f.fixGate(summary, undefined, undefined, 'submit', check);
out.panel = inspect(panelGate);
out.direct = inspect(directGate);
""")
    assert out['panel'] == out['direct']
    assert out['panel']['spinners'] == 0
    assert out['panel']['warnState'] == 'stopped'
    assert out['panel']['hasRetry'] is True


def test_server_timeout_survives_reload_without_worker_or_page_clock(client_modules):
    out = run_node(client_modules, r"""
const summary = {checking: false, check_status: 'not_started', check_queued_at: '2026-10-04T10:00:00Z'};
out.reloaded = r.summaryGateCheck(summary, {current: false, live: {partial: true}});
out.words = r.checkStoppedWords('CHECK_NOT_STARTED');
out.newer = r.summaryGateCheck({...summary, checked_at: '2026-10-04T11:00:00Z'}, {current: true});
""")
    assert out['reloaded'] == {'kind': 'unstarted', 'words': "Check hasn't started"}
    assert out['words'] == out['reloaded']['words']
    assert out['newer'] == {'kind': 'idle', 'words': ''}


CHECKED = 'Checked: nothing must be fixed.'
# A Submit that stops while the person is still on that rota, in the same session and access, always says so (app.ts
# publishDialog `stopped`); one whose page was left, or whose session or access went, ends quietly.
CHANGED = 'The rota changed while it was being checked · press Submit again.'
CHECKING = 'This rota is already being checked · press Submit when the check ends.'
# The draft's check generation (app.ts checkGenerations, moveCheckGeneration, checkGeneration), cut as one block.
GENERATION = r'\n(const checkGenerations = new Map\(\);\n.*?\nfunction checkGeneration\(.*?\n\})\n'


def manual_check_harness(client_modules):
    """The compiled manual check (`runManualCheck`, its press, worker proof and list match) over the state, route,
    access and draws a test controls. `drawn()` is one page draw as renderPage, schedulePage, drawFixPanel and fixPage
    record it for the press (app.ts): the footer beside the planner, the docked panel or the Fix list page."""
    from tests.test_client_app_fragments import cut

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    parts = [
        cut(source, r'\n(const issuesDraft = .*?;\nconst checkViewDraft = .*?;\n)'),
        cut(source, r'\n(const checkSurface = .*?\};\n)'),
        # The openings of Submit and Publish (app.ts reviewRuns, openStep): the page's own, over the real loading.js joinRun.
        cut(source, r'\n(const reviewRuns = new Map\(\);\n.*?\nconst openStep = .*?\n\}\);\n)'),
        cut(source, r'\n(function noteVisit\(\) \{.*?\n\})\n') + '\n',
        cut(source, r'\n(function expireManualPress\(.*?\nfunction releaseManualCheck\(.*?\n\})\n') + '\n',
        cut(source, r'\n(function workerConflict\(.*?\nfunction checkSuperseded\(.*?\n\})\n') + '\n',
        cut(source, r'\n(function checkReceipt\(.*?\nfunction receiptListed\(.*?\n\})\n') + '\n',
        cut(source, r'\n(const summaryMatchesCheck = .*?;\nconst listMatchesCheck = .*?;\n)'),
        cut(source, r'\n(async function runManualCheck\([^\n]*\{.*?\n\})\n') + '\n',
    ]
    return (f"const {{compareCheckedAt}} = await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});"
            f"const {{joinRun,dropRun}} = await import({json.dumps((client_modules / 'loading.js').as_uri())});") + r"""
const onSessionReset = () => {};
let stepSaveBlock = () => null;
const CAPABILITY = {COORDINATOR:'coordinator',APPROVER:'approver',PROGRAMME_LEAD:'programme_lead'}, TERMS = {needsCheck:'Needs a check'};
// An account adopted by refreshOnce carries its own roles; the test's own account follows `roles`.
let roles = ['coordinator'], session = 1, me = {identity_id:'u1'};
const permits = k => !!me && (me.roles ?? roles).includes(k), sessionKey = () => session;
const editableDraft = w => w.owner !== 'someone else';
let view = 'schedule', routeParts = ['week'], routeQuery = new URLSearchParams(), workspaceId = 'w';
const schedSubPage = () => routeParts[0] === 'issues' ? 'issues' : '';
let manualPress = null, latestRender = Promise.resolve(), latestFixPanel = Promise.resolve();
const manualRequests = new Map(), manualHolds = new WeakMap();
// The visit (app.ts checkVisit, moved by setRoute) and a check of the draft already going (app.ts checkObserved): only
// the automatic check unless a test says more (no job list is held, none followed).
let checkVisit = 0, visitShown = '';
let checkObserved = (id, revision) => autoCheckOwns(id, revision);
// The jobs this page follows by itself (app.ts checksFollowed): none unless a test says so.
const checksFollowed = new Map();
// A press whose surface was left reads the draft again quietly once its check landed (app.ts rereadDraft).
const rereadDraft = (id, revision) => calls.push('reread:' + id + ':' + revision);
let autoCheckKey = '', checkCancelled = '', checkStop = null, checkUnstarted = '', autoChecking = false, checkJob = null;
const scheduleCache = {drafts:new Map()}, fixCache = new Map(), rotaWorkers = new Map(), rotaWorkerReads = new Map();
const jobWorkers = new Map(), saveCheckClock = new Map(), checkOwed = new Map(), summaryRevisions = new Map();
const clearRotaWorkerTimer = () => {}, forgetWholeRead = () => {}, checkWake = () => {};
let known = 0;
const knownRevision = () => known || undefined;
let renderSerial = 0, renderedSerial = 0, refreshFailed = false, pageFailed = false, fixPanelRota = '', fixDraws = 0;
const serverChecking = v => v?.scope === 'command_changes';
let stalled = true;
const checkStalled = () => stalled, checkMissedStart = code => code === 'CHECK_NOT_STARTED';
const calls = [];
let takeOverJob = async id => {calls.push('take:' + id);return {cancelled:false, job:{id, status:'running'}};};
let readWorkers = (id, w, then, fresh) => {calls.push('proof:' + id);return Promise.resolve();};
// The draft's check job as the press reads it now (app.ts liveValidationJob): none unless a test says so.
let liveValidationJob = async () => ({superseded:false});
// A job found going is followed to its end (app.ts followCheckJob).
let followCheckJob = (id, w, job) => calls.push('follow:' + job.id);
const checkSeen = job => calls.push(job.status);
// A notice's action (Retry) is kept, so a test can press it later.
let noticeAction = null;
const knowRevision = () => {};
const notify = (text, kind, action) => {calls.push(text);noticeAction = action ?? null;}, reportError = e => calls.push('error:' + (e?.message || e));
const alive = n => !!n && n.isConnected !== false, redrawAfterPress = (_, run) => run();
const button = (cls = 'button fix-check-again', text = 'Check again') => {
  const attrs = {};
  return {isConnected:true, disabled:false, classList:{contains:c => cls.split(' ').includes(c)},
    lastElementChild:{textContent:text}, attrs, setAttribute(k, v) {attrs[k] = String(v);}, removeAttribute(k) {delete attrs[k];}};
};
let onScreen = [];
globalThis.document = {querySelectorAll: () => onScreen, querySelector: () => null};
const tick = async () => { for (let i = 0; i < 10; i++) await new Promise(r => setImmediate(r)); };
const deferred = () => {let resolve, reject;const promise = new Promise((y, n) => {resolve = y;reject = n;});return {promise, resolve, reject};};
const validation = {fingerprint:'fp2', evaluated_at:'2026-10-03T07:02:05.654129+00:00', error_count:0, warning_count:0};
const stale = (revision = 1) => ({id:'w', status:'draft', revision, validation_current:false,
  validation:{fingerprint:'fp1', evaluated_at:'2026-10-03T07:00:00+00:00'}});
const checked = (revision = 1, patch = {}) => ({id:'w', status:'draft', revision, validation_current:true, validation:{...validation, ...patch}});
// The lean list says Z for the same instant (compareCheckedAt keeps the microseconds).
const listFor = (w, summary = {}) => ({workspace_id:w.id, revision:w.revision, fingerprint:w.validation.fingerprint,
  summary:{checking:false, check_status:'succeeded', checked_at:String(w.validation.evaluated_at).replace('+00:00', 'Z'), ...summary}, causes:[]});
const fresh = w => w.validation_current === true && !serverChecking(w.validation);
// One page draw that won (renderPage retires a left press first), recorded as each surface records it.
function drawn({w = checked(), list = listFor(w), footer = fresh(w), gate = 'idle', panel = 'drawn'} = {}) {
  retireManualPress();
  const serial = ++renderSerial;renderedSerial = serial;
  const press = manualPress;
  if (press?.id === w.id && manualAccess(press, w)) {
    const root = {isConnected:true};
    if (routeParts[0] === 'issues') press.mounted = gate === 'idle' ? {serial, root, workspace:w, list} : undefined;
    else {
      press.footer = footer ? {serial, root, workspace:w} : undefined;
      if (fixPanelRota === w.id && panel !== 'failed') {
        const n = ++fixDraws;
        press.mounted = gate === 'idle' ? {serial, root:{isConnected:true}, workspace:w, list, panelDraw:n} : undefined;
      } else if (panel === 'failed') ++fixDraws;  // its read failed: nothing painted for this draw
    }
  }
  return serial;
}
let receipt = {id:'w', revision:1};
let command = async kind => {calls.push(kind);return {workspace:{...receipt, validation}, validation};};
let refresh = async () => {drawn();};
""" + ''.join(parts)


def test_retry_follows_a_claim_and_never_announces_retained_findings_as_checked(client_modules):
    from tests.test_client_app_fragments import node

    out = node(manual_check_harness(client_modules) + r"""
// The take-over is traced on its own (`taken`), so the landed sequence below stays exactly as it was.
const taken = [];
takeOverJob = async id => {taken.push(id);return {cancelled:false, job:{id, status:'running'}};};
autoCheckKey = 'w:1:pending';autoChecking = true;checkJob = {id:'job', key:autoCheckKey, status:'queued', w:stale()};
jobWorkers.set('job', {workspace_id:'w', revision:1, worker_liveness:'running', worker_heartbeat_max_age_seconds:30});
await runManualCheck(stale());
calls.push(autoChecking && checkJob.id === 'job');
checkJob = null;
autoChecking = false;
refresh = async () => {drawn({w:stale()});};  // the check's result is not on screen: retained findings
await runManualCheck(stale());
refresh = async () => {drawn();};
await runManualCheck(stale());
console.log(JSON.stringify({taken, got:calls}));
""")
    # The joined job, proven this revision's own, is taken over once (only the press's own trace).
    assert out['taken'] == ['job'], out
    got = out['got']
    assert got == ['running', True, 'workspace.validate', 'workspace.validate', 'Checked: nothing must be fixed.']


def test_checked_is_said_once_only_for_the_result_the_pressed_surface_drew(client_modules):
    """Checked is said once, for the receipt's check, as the winning draw painted it on the surface that was pressed:
    the planner's connected footer (and the docked panel beside it), or the Fix list page. A same-address reparse keeps
    the press; a departure, even back to the same draft, a withdrawn or regranted access, a reset, a failed or older
    draw, a detached, busy or superseded list, and other inputs never confirm and never report late. A check never
    moves the revision (planning.py lifecycle): an answer naming another revision than the one asked is no receipt."""
    from tests.test_client_app_fragments import node

    got = node(manual_check_harness(client_modules) + r"""
const modes = ['planner', 'panel', 'page', 'reparse', 'otherRevisionReply',
  'noFooter', 'detachedFooter', 'detachedPanel', 'panelFailed', 'pageNotIdle', 'listChecking', 'listOtherRevision',
  'listOtherStamp', 'otherInputs', 'newEdit', 'refreshFailed', 'pageFailed', 'skipped', 'left', 'returned', 'pageLeft',
  'withdrawn', 'draftWithdrawn', 'reset', 'leftError', 'liveError', 'supersededError'];
const out = {};
for (const mode of modes) {
  calls.length = 0;manualPress = null;manualRequests.clear();scheduleCache.drafts.clear();
  roles = ['coordinator'];session = 1;known = 0;workspaceId = 'w';refreshFailed = false;pageFailed = false;
  routeParts = [mode === 'page' || mode === 'pageNotIdle' || mode === 'pageLeft' ? 'issues' : 'week'];
  routeQuery = new URLSearchParams(routeParts[0] === 'issues' ? 'draft=w' : '');
  fixPanelRota = ['panel', 'detachedPanel', 'panelFailed', 'listChecking', 'listOtherRevision', 'listOtherStamp'].includes(mode) ? 'w' : '';
  receipt = {id:'w', revision:mode === 'otherRevisionReply' ? 2 : 1};
  const answer = deferred();
  command = async kind => {calls.push(kind);await answer.promise;return {workspace:{...receipt, validation}, validation};};
  const w = checked(receipt.revision);
  refresh = async () => {
    calls.push('refresh');
    if (mode === 'skipped') return;
    if (mode === 'refreshFailed') refreshFailed = true;
    if (mode === 'pageFailed') pageFailed = true;
    const list = mode === 'listChecking' ? listFor(w, {checking:true, check_status:'running'})
      : mode === 'listOtherRevision' ? {...listFor(w), revision:2}
      : mode === 'listOtherStamp' ? listFor(w, {checked_at:'2026-10-03T07:02:05.654130Z'}) : listFor(w);
    const shown = mode === 'otherInputs' ? checked(1, {fingerprint:'fp3'}) : w;
    drawn({w:shown, list, gate:mode === 'pageNotIdle' ? 'waiting' : 'idle', footer:mode !== 'noFooter' && fresh(shown),
      panel:mode === 'panelFailed' ? 'failed' : 'drawn'});
    if (mode === 'panelFailed' && manualPress) manualPress.mounted = {serial:renderedSerial - 1, root:{isConnected:true}, workspace:w, list:listFor(w), panelDraw:fixDraws - 1};
    if (mode === 'detachedFooter') manualPress.footer.root.isConnected = false;
    if (mode === 'detachedPanel') manualPress.mounted.root.isConnected = false;
    if (mode === 'newEdit') scheduleCache.drafts.set('w', {workspace:{...w, revision:2}});
  };
  const pending = runManualCheck(stale());
  await tick();
  if (mode === 'reparse') {routeParts = [...routeParts];retireManualPress();}
  if (mode === 'left') {workspaceId = 'x';retireManualPress();}
  if (mode === 'returned') {workspaceId = 'x';retireManualPress();workspaceId = 'w';retireManualPress();}
  if (mode === 'pageLeft') {routeQuery = new URLSearchParams('draft=x');retireManualPress();routeQuery = new URLSearchParams('draft=w');}
  if (mode === 'withdrawn') {roles = [];retireManualPress();roles = ['coordinator'];}
  if (mode === 'draftWithdrawn') refresh = async () => {calls.push('refresh');drawn({w:{...w, owner:'someone else'}});};
  if (mode === 'reset') {session = 2;resetManualChecks();}
  const busy = manualRequests.has('w');
  if (mode === 'leftError' || mode === 'liveError' || mode === 'supersededError') {
    if (mode === 'leftError') {workspaceId = 'x';retireManualPress();}
    if (mode === 'supersededError') known = 2;  // a later save of the draft is known before the refusal lands
    answer.reject(new Error('Refused'));
  } else answer.resolve();
  await pending;
  out[mode] = {calls:[...calls], busy, after:manualRequests.size, press:manualPress === null};
}
console.log(JSON.stringify(out));
""")
    for mode, seen in got.items():
        said = [c for c in seen['calls'] if c.startswith('Checked') or c.startswith('error:')]
        expected = [CHECKED] if mode in ('planner', 'panel', 'page', 'reparse') else \
            ['error:Refused'] if mode == 'liveError' else []
        assert said == expected, (mode, seen)
        assert seen['calls'][0] == 'workspace.validate', (mode, seen)
        assert seen['after'] == 0 and seen['press'], (mode, seen)  # nothing held after it settles
        # A withdrawn access or a reset drops the request at once: the next grant or account is never held by it.
        assert seen['busy'] == (mode not in ('withdrawn', 'reset')), (mode, seen)
        # v8 review finding 5: a press whose surface was left (even back to the same draft) touches nothing of what
        # shows the draft now and asks for no foreground refresh; its landed check reads the draft again quietly.
        departed = mode in ('left', 'returned', 'pageLeft')
        assert ('reread:w:1' in seen['calls']) == departed, (mode, seen)
        assert ('refresh' in seen['calls']) == (mode not in ('left', 'returned', 'pageLeft', 'withdrawn', 'reset',
                                                             'leftError', 'liveError', 'supersededError')), (mode, seen)


def test_checked_waits_for_the_page_and_panel_draws_that_won(client_modules):
    """A display change during the refresh replaces its draw, and a panel draw can replace the docked one: Checked
    waits for the draws that won and is said only when they painted the checked draft."""
    from tests.test_client_app_fragments import node

    got = node(manual_check_harness(client_modules) + r"""
const out = {};
for (const mode of ['replaced', 'replacedFailed', 'panelReplaced', 'panelReplacedStale']) {
  calls.length = 0;manualPress = null;pageFailed = false;
  routeParts = ['week'];fixPanelRota = mode.startsWith('panel') ? 'w' : '';
  const first = deferred(), second = deferred(), dock = deferred();
  refresh = async () => {renderSerial++;latestRender = first.promise;if (fixPanelRota) latestFixPanel = dock.promise;};
  const pending = runManualCheck(stale());
  await tick();
  out[mode] = [calls.splice(0)];
  if (mode.startsWith('panel')) {
    renderSerial--;drawn({panel:'failed'});first.resolve();await tick();
    out[mode].push(calls.splice(0));
    // The panel draw the page started was replaced by another one (Show all, a gate change).
    const next = deferred();latestFixPanel = next.promise;dock.resolve();await tick();
    out[mode].push(calls.splice(0));
    const n = ++fixDraws, w = checked();
    manualPress.mounted = mode === 'panelReplaced' ? {serial:renderedSerial, root:{isConnected:true}, workspace:w, list:listFor(w), panelDraw:n}
      : {serial:renderedSerial, root:{isConnected:true}, workspace:w, list:listFor(w), panelDraw:n - 1};
    next.resolve();await pending;
  } else {
    renderSerial++;latestRender = second.promise;first.resolve();
    await tick();
    out[mode].push(calls.splice(0));
    renderSerial--;drawn();
    if (mode === 'replacedFailed') pageFailed = true;
    second.resolve();await pending;
  }
  out[mode].push(calls.splice(0));
}
console.log(JSON.stringify(out));
""")
    assert got['replaced'] == [['workspace.validate'], [], [CHECKED]]
    assert got['replacedFailed'] == [['workspace.validate'], [], []]
    assert got['panelReplaced'] == [['workspace.validate'], [], [], [CHECKED]]
    assert got['panelReplacedStale'] == [['workspace.validate'], [], [], []]


def test_two_presses_on_one_draft_never_unlock_or_speak_for_each_other(client_modules):
    """One request per draft. After A's request settles, B may press while A still waits for its draw: in either
    order of finishing, only B may say Checked, once, A's late finish never frees B's controls, and B's finish frees
    them all."""
    from tests.test_client_app_fragments import node

    got = node(manual_check_harness(client_modules) + r"""
const out = {};
const answer = () => ({workspace:{...receipt, validation}, validation});
for (const order of ['A first', 'B first']) {
  calls.length = 0;manualPress = null;manualRequests.clear();routeParts = ['week'];fixPanelRota = '';
  const gate = button();onScreen = [gate];
  const sentA = deferred(), drawA = deferred(), sentB = deferred(), drawB = deferred();
  command = async kind => {calls.push(kind + ':A');await sentA.promise;return answer();};
  refresh = async () => {await drawA.promise;drawn();};
  const a = runManualCheck(stale());
  await tick();
  await runManualCheck(stale());  // A's request is on its way: a second press asks nothing
  const held = [gate.disabled, gate.attrs['aria-busy'] ?? null, manualRequests.size];
  sentA.resolve();await tick();  // A's request settled: its draw is still to come
  command = async kind => {calls.push(kind + ':B');await sentB.promise;return answer();};
  refresh = async () => {await drawB.promise;drawn();};
  const b = runManualCheck(stale());  // B presses the same mounted control
  await tick();
  const takenOver = [gate.disabled, manualRequests.size];
  const said = () => calls.filter(c => c.startsWith('Checked')).length;
  if (order === 'A first') {
    drawA.resolve();await a;
    const afterA = [gate.disabled, said()];
    sentB.resolve();drawB.resolve();await b;
    out[order] = {held, takenOver, afterA, end:[gate.disabled, gate.attrs['aria-busy'] ?? null, manualRequests.size, manualPress]};
  } else {
    sentB.resolve();drawB.resolve();await b;
    const afterB = [gate.disabled, gate.attrs['aria-busy'] ?? null, said()];
    gate.disabled = true;  // a newer draw holds it again: A's late finish must not free it
    drawA.resolve();await a;
    out[order] = {held, takenOver, afterB, afterA:[gate.disabled, said()]};
  }
  out[order].calls = [...calls];
}
console.log(JSON.stringify(out));
""")
    for order in ('A first', 'B first'):
        assert got[order]['held'] == [True, 'true', 1], got
        assert got[order]['takenOver'] == [True, 1], got
        assert got[order]['calls'] == ['workspace.validate:A', 'workspace.validate:B', CHECKED], got
    assert got['A first']['afterA'] == [True, 0]  # A finished first: B still holds the control, A said nothing
    assert got['A first']['end'] == [False, None, 0, None]
    assert got['B first']['afterB'] == [False, None, 1]
    assert got['B first']['afterA'] == [True, 1]  # B already done: A never speaks and never frees a later hold


def test_manual_check_takes_over_only_a_proven_job_of_its_own_revision(client_modules):
    """A joined or merely shown queued job is set aside only with a worker summary read after it was seen, for the
    very draft and revision behind the control. A later revision's job, an unproven one, a stale control, or a job a
    worker started meanwhile is never taken over and never checked twice."""
    from tests.test_client_app_fragments import node

    got = node(manual_check_harness(client_modules) + r"""
const summary = revision => ({workspace_id:'w', revision, worker_liveness:'running', worker_heartbeat_max_age_seconds:30});
const out = {};
const run = async (name, setup, w = stale(), observed = null) => {
  calls.length = 0;manualPress = null;manualRequests.clear();jobWorkers.clear();known = 0;checkJob = null;autoChecking = false;autoCheckKey = '';
  routeParts = ['week'];roles = ['coordinator'];takeOverJob = async id => {calls.push('take:' + id);return {cancelled:true, job:{id, status:'cancelled'}};};
  readWorkers = (id, row, then, again) => {calls.push('proof:' + id + ':' + !!again);return Promise.resolve();};
  // The control shows no job: the press finds it by reading the draft's jobs now.
  liveValidationJob = async row => {calls.push('jobs:' + row.id);return {superseded:false, job:observed ?? undefined};};
  setup();
  await runManualCheck(w);
  out[name] = [...calls];
};
const joined = (revision = 1) => {autoChecking = true;autoCheckKey = `w:${revision}:pending`;checkJob = {id:'job', key:autoCheckKey, status:'queued', w:stale(revision)};};
await run('joinedLater', () => {joined();jobWorkers.set('job', summary(2));});
await run('joinedUnproven', () => {joined();});
await run('joinedOtherRevision', () => {joined(2);jobWorkers.set('job', summary(2));});
await run('joinedProven', () => {joined();jobWorkers.set('job', summary(1));});
const queued = {id:'shown', workspace_id:'w', status:'queued'};
await run('observedLater', () => {readWorkers = (id, row, then, again) => {calls.push('proof:' + id + ':' + !!again);jobWorkers.set(id, summary(2));return Promise.resolve();};}, stale(), queued);
await run('observedProven', () => {readWorkers = (id, row, then, again) => {calls.push('proof:' + id + ':' + !!again);jobWorkers.set(id, summary(1));return Promise.resolve();};}, stale(), queued);
await run('observedStarted', () => {
  readWorkers = (id, row, then, again) => {calls.push('proof:' + id + ':' + !!again);jobWorkers.set(id, summary(1));return Promise.resolve();};
  takeOverJob = async id => {calls.push('take:' + id);return {cancelled:false, job:{id, status:'running'}};};
  refresh = async () => {calls.push('refresh');drawn();};
}, stale(), queued);
refresh = async () => {drawn();};
await run('observedUnread', () => {readWorkers = (id, row, then, again) => {calls.push('proof:' + id + ':' + !!again);return Promise.reject(new Error('Offline'));};}, stale(), queued);
await run('observedRunning', () => {refresh = async () => {calls.push('refresh');drawn();};}, stale(), {...queued, status:'running'});
refresh = async () => {drawn();};
await run('jobsUnread', () => {liveValidationJob = async () => {calls.push('jobs:w');throw new Error('Offline');};});
await run('noJob', () => {});
await run('staleControl', () => {known = 2;});
await run('newerKey', () => {autoCheckKey = 'w:2:fp';});
// A retained control after the access was withdrawn, or on a draft no longer this person's: nothing is set aside.
await run('joinedNoAccess', () => {joined();jobWorkers.set('job', summary(1));roles = [];});
await run('joinedNotEditable', () => {joined();jobWorkers.set('job', summary(1));}, {...stale(), owner:'someone else'});
roles = ['coordinator'];
// Job activity kept moving while the jobs were read: nothing is concluded or asked, and the page is drawn as it is.
await run('superseded', () => {liveValidationJob = async row => {calls.push('jobs:' + row.id);return {superseded:true};};
  refresh = async () => {calls.push('refresh');drawn();};});
refresh = async () => {drawn();};
// An automatic check of the draft joined, or asked for, while the jobs or the proof are read: nothing is asked.
await run('joinedDuringRead', () => {liveValidationJob = async row => {calls.push('jobs:' + row.id);
  autoChecking = true;autoCheckKey = 'w:1:pending';checkJob = {id:'auto', key:autoCheckKey, status:'queued', w:stale()};return {superseded:false};};});
await run('askedDuringProof', () => {readWorkers = (id, row, then, again) => {calls.push('proof:' + id + ':' + !!again);
  jobWorkers.set(id, summary(1));autoChecking = true;autoCheckKey = 'w:1:fp';return Promise.resolve();};}, stale(), queued);
// The access is withdrawn while the jobs are read: nothing is asked.
await run('withdrawnDuringRead', () => {liveValidationJob = async row => {calls.push('jobs:' + row.id);roles = [];return {superseded:false};};});
roles = ['coordinator'];
// A joined check's take-over answers after the press lost the check: no shared state changes; its own wait reads the end.
await run('joinedLostAtTakeOver', () => {joined();jobWorkers.set('job', summary(1));
  takeOverJob = async id => {calls.push('take:' + id);roles = [];return {cancelled:true, job:{id, status:'cancelled'}};};});
out.joinedLostState = [autoChecking, checkJob?.id ?? null, checkCancelled];
roles = ['coordinator'];
console.log(JSON.stringify(out));
""")
    assert got['joinedLater'] == [] and got['joinedUnproven'] == [] and got['joinedOtherRevision'] == []
    assert got['joinedProven'] == ['take:job', 'cancelled', 'workspace.validate', CHECKED]
    assert got['observedLater'] == ['jobs:w', 'proof:shown:true']
    assert got['observedProven'] == ['jobs:w', 'proof:shown:true', 'take:shown', 'workspace.validate', CHECKED]
    assert got['observedStarted'] == ['jobs:w', 'proof:shown:true', 'take:shown', 'follow:shown', 'refresh']
    assert got['observedUnread'] == ['jobs:w', 'proof:shown:true', 'error:Offline']  # no proof: said, never taken over
    assert got['observedRunning'] == ['jobs:w', 'follow:shown', 'refresh']  # followed, never checked beside
    assert got['jobsUnread'] == ['jobs:w', 'error:Offline']  # the jobs could not be read: nothing asked
    assert got['noJob'] == ['jobs:w', 'workspace.validate', CHECKED]
    assert got['staleControl'] == [] and got['newerKey'] == []
    assert got['joinedNoAccess'] == [] and got['joinedNotEditable'] == []
    assert got['superseded'] == ['jobs:w', 'refresh']  # an out-of-date answer proves nothing: never a check beside a job
    assert got['joinedDuringRead'] == ['jobs:w'] and got['withdrawnDuringRead'] == ['jobs:w']
    assert got['askedDuringProof'] == ['jobs:w', 'proof:shown:true']
    assert got['joinedLostAtTakeOver'] == ['take:job'] and got['joinedLostState'] == [True, 'job', '']


def test_a_joined_check_keeps_one_proof_and_is_taken_over_only_when_proven(client_modules):
    """autoCheck and runCheck join the same job twice: one join, one proof read and one take-over timer. A summary of
    a later revision, or none, schedules no take-over, and checkDue never sets such a job aside."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    stoppable = cut(source, r'\n(const checkStoppable = .*?\n\};)\n')
    due = cut(source, r'\n(const checkDue = .*?\n\};)\n')
    proof = cut(source, r'\n(function workerConflict\(.*?\nfunction checkSuperseded\(.*?\n\})\n')
    got = node(f"const {{checkCancellable}} = await import({json.dumps((client_modules / 'rule_check_api.js').as_uri())});" + r"""
let checkJob = null, checkDueTimer, autoChecking = true, autoCheckKey = 'w:1:fp', me = {id:'u1'}, known = 0, viewing = 'w';
const jobWorkers = new Map(), rotaWorkers = new Map(), checkOwed = new Map(), scheduleCache = {drafts:new Map()}, fixCache = new Map();
const summaryRevisions = new Map();
const checkTaken = new Set(), knownRevision = () => known || undefined, checkViewDraft = () => viewing;
const reads = [], timers = [], taken = [];
let answer = null;
const readWorkers = (id, w, then) => {reads.push(id);jobWorkers.set(id, answer);then();return Promise.resolve();};
const sayCancel = () => {}, sayCheck = () => {}, checkBusy = () => false, redraw = () => {};
const checkBoundMs = () => 0, checkStalled = () => false, checkTakeover = () => true, takeOver = job => taken.push(job.id);
// The person may still check the draft (app.ts manualAllowed).
let allowed = true;
const manualAllowed = () => allowed;
globalThis.window = {clearTimeout() {}, setTimeout(f) {timers.push(f);return timers.length;}};
""" + proof + '\n' + stoppable + '\n' + due + r"""
const w = {id:'w', revision:1}, job = {id:'j', status:'queued', created_at:'2026-10-03T07:00:00Z'};
const out = {};
answer = {workspace_id:'w', revision:1, worker_liveness:'running', worker_heartbeat_max_age_seconds:30};
checkStoppable(job, autoCheckKey, w);const first = checkJob;checkStoppable(job, autoCheckKey, w);
out.once = [first === checkJob, reads.length, timers.length];
timers.splice(0)[0]();out.proven = taken.splice(0);
checkJob = null;reads.length = 0;jobWorkers.clear();
answer = {workspace_id:'w', revision:2, worker_liveness:'running', worker_heartbeat_max_age_seconds:30};
checkStoppable(job, autoCheckKey, w);out.later = [reads.length, timers.length];
checkDue('j');out.laterDue = taken.splice(0);
jobWorkers.delete('j');checkDue('j');out.unprovenDue = taken.splice(0);
jobWorkers.set('j', {...answer, revision:1});known = 2;checkDue('j');out.supersededDue = taken.splice(0);
// Proven and current, but another draft is on screen: never taken over from there; back on the draft it is.
known = 0;viewing = 'x';timers.length = 0;checkDue('j');out.awayDue = taken.splice(0);
// The surviving wait asks again by itself (its own timer, as while someone is mid-task): still away, it waits on; once
// its draft is shown, the timer it left takes the job over, with no call from the test.
out.awayRetry = timers.length;timers.splice(0)[0]();out.stillAway = [taken.splice(0), timers.length];
viewing = 'w';timers.splice(0)[0]();out.rearmed = taken.splice(0);
checkDue('j');out.backDue = taken.splice(0);
// A withdrawn access never sets the job aside, and leaves no timer asking again.
allowed = false;timers.length = 0;checkDue('j');viewing = 'x';checkDue('j');out.withdrawnDue = [taken.splice(0), timers.length];
allowed = true;viewing = 'w';
// A running job is proven too (its Cancel waits for it), but never gets a take-over timer.
checkJob = null;reads.length = 0;timers.length = 0;jobWorkers.clear();
answer = {workspace_id:'w', revision:1, worker_liveness:'running', worker_heartbeat_max_age_seconds:30};
checkStoppable({...job, id:'r', status:'running'}, autoCheckKey, w);out.running = [reads, timers.length];
console.log(JSON.stringify(out));
""")
    assert got == {'once': [True, 1, 1], 'proven': ['j'], 'later': [1, 0], 'laterDue': [], 'unprovenDue': [], 'supersededDue': [],
                   'awayDue': [], 'awayRetry': 1, 'stillAway': [[], 1], 'rearmed': ['j'], 'backDue': ['j'],
                   'withdrawnDue': [[], 0], 'running': [['r'], 0]}


def test_the_docked_panel_records_only_its_own_idle_paint_for_the_press(client_modules):
    """drawFixPanel is what a press beside the planner confirms against: only the latest panel draw, painted idle for
    the press's draft, is recorded; a failed panel read records nothing, and a draw drawn busy is drawn again when the
    request settles."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    draw_fix = cut(source, r'\n(async function drawFixPanel\(force = false\) \{.*?\n\})\n')
    generation = cut(source, GENERATION)
    got = node(f"const {{gateBusy}} = await import({json.dumps((client_modules / 'rule_check_api.js').as_uri())});" + r"""
let fixPanelRota = 'w', workspaceId = 'w', fixDraws = 0, fixRefreshing = false, fixFocus = null, autoChecking = false, renderSerial = 7;
let fixClosedMidDraw = null, checkVisit = 0;
// No later revision of the draft is known (app.ts checkSuperseded; its own cases: the revision test below).
const checkSuperseded = () => false;
let gate = {kind:'idle'}, failRead = false;
const w = {id:'w', status:'draft', revision:1}, list = {workspace_id:'w', revision:1, summary:{must:0, could:0}, causes:[]};
const scheduleCache = {drafts:new Map([['w', {workspace:w}]])}, fixCache = new Map(), footerFrom = new Map(), footerRedrawn = new WeakSet();
const manualRequests = new Map(), errors = [];
let manualPress = {id:'w', surface:'planner:w', restore:new Map()};
// The session, access epoch (app.ts checkAccessEpoch) and roles the panel's draw was made in.
let session = 1, checkAccessEpoch = 0, roles = ['coordinator'];
const sessionKey = () => session, CAPABILITY = {COORDINATOR:'coordinator', APPROVER:'approver', AUDITOR:'auditor'};
const permits = (...k) => k.some(x => roles.includes(x));
const manualAccess = (press, row) => row?.id === press.id && manualPress === press;
const planOnDesk = () => true, closeDock = () => {}, wholeRota = async () => ({workspace:w}), checkViewDraft = () => workspaceId;
// `during`: what happens while the panel's list is read (another panel draw, the panel closed, the draft left).
let during = () => {};
const fixListFor = async () => {during();if (failRead) throw new Error('down');return list;};
const reportError = e => errors.push(e.message), couldntLoad = s => s, redraw = () => {};
const focusIn = () => () => {}, stopAsking = () => {}, ringCause = () => {};
const rotaFixGateCheck = () => gate, watchGateCheck = () => {}, fixHooks = () => ({}), fixFocusHooks = () => ({});
const fixPanelNodes = () => [], readyStep = () => null, focusedCause = () => null, alive = () => true, redrawAfterPress = (_, run) => run();
const checkStalled = () => false, checkSaid = () => '', checkStarted = 0, startTick = () => {}, el = () => ({}), button = () => ({});
let body = null;
const dockPanel = ({build}) => {body = {replaceChildren() {}, setAttribute() {}, removeAttribute() {}};build({body});};
globalThis.document = {querySelector: () => null};
""" + generation + '\n' + draw_fix + r"""
const out = {};
await drawFixPanel();out.idle = [manualPress.mounted?.panelDraw, manualPress.mounted?.serial, manualPress.mounted?.root === body, manualPress.mounted?.list === list];
gate = {kind:'running'};await drawFixPanel();out.busy = manualPress.mounted ?? null;
gate = {kind:'idle'};failRead = true;await drawFixPanel();out.failed = [manualPress.mounted ?? null, fixDraws, errors.length];
failRead = false;manualPress = {id:'w', surface:'issues:w', restore:new Map()};await drawFixPanel();out.page = manualPress.mounted ?? null;
const request = {restore:new Map()};manualRequests.set('w', request);manualPress = null;await drawFixPanel();out.redrawn = request.restore.has(body);
// A failed read is said only by the draw still current, for the panel still open beside its draft's planner.
manualRequests.clear();failRead = true;errors.length = 0;
for (const [name, change, undo] of [['replaced', () => {fixDraws++;}, () => {}], ['closed', () => {fixPanelRota = '';}, () => {fixPanelRota = 'w';}],
    ['left', () => {workspaceId = 'x';}, () => {workspaceId = 'w';}],
    // v5 finding 6: a reset, a withdrawn coordinator access (even regranted since) or no planner access any more.
    ['reset', () => {session = 2;}, () => {session = 1;}], ['withdrawn', () => {checkAccessEpoch++;}, () => {}],
    ['unseen', () => {roles = [];}, () => {roles = ['coordinator'];}]]) {
  during = change;await drawFixPanel();undo();out[name] = errors.length;
}
// A check request of the draft on its way when the draw started, dropped meanwhile (a reset or withdrawal expires it).
const dropped = {restore:new Map(), expired:false};manualRequests.set('w', dropped);
during = () => {dropped.expired = true;manualRequests.delete('w');};await drawFixPanel();out.dropped = errors.length;
during = () => {};await drawFixPanel();out.current = errors.length;
// Anyone who may see the planner still hears it (an approver).
roles = ['approver'];await drawFixPanel();out.approver = errors.length;
console.log(JSON.stringify(out));
""")
    assert got['idle'] == [1, 7, True, True]
    assert got['busy'] is None
    assert got['failed'] == [None, 3, 1]  # the older paint was cleared by the busy draw; a failed read paints nothing
    assert got['page'] is None and got['redrawn'] is True
    assert [got['replaced'], got['closed'], got['left'], got['current']] == [0, 0, 0, 1], got
    assert [got['reset'], got['withdrawn'], got['unseen'], got['dropped'], got['approver']] == [0, 0, 0, 0, 2], got


def test_fix_panel_failures_follow_revision_and_request_and_a_close_mid_draw_waits_for_its_end(client_modules):
    """v6 blocker 3, v7 review: the docked Fix list's failed read is said only for the revision it read (no later one
    held, known or named by a worker summary) and in the draft's check generation it started in (app.ts
    checkGeneration): a request asked, given back or replaced meanwhile says nothing, even one asked and answered in
    between with none on its way before or after (a footer's check that completed), and so does a page left and come
    back to. A close called during the panel's synchronous redraw is decided at its end: a redraw that keeps the panel
    docked retires nothing, one that leaves no Fix list docked closes it for good (the press beside it expires), as a
    close outside a draw does at once."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    draw_fix = cut(source, r'\n(async function drawFixPanel\(force = false\) \{.*?\n\})\n')
    proof = cut(source, r'\n(function workerConflict\(.*?\nfunction checkSuperseded\(.*?\n\})\n')
    generation = cut(source, GENERATION)
    got = node(f"const {{gateBusy}} = await import({json.dumps((client_modules / 'rule_check_api.js').as_uri())});" + r"""
let fixPanelRota = 'w', workspaceId = 'w', fixDraws = 0, fixRefreshing = false, fixClosedMidDraw = null, fixFocus = null;
let autoChecking = false, renderSerial = 7, known = 0, failRead = false, manualPress = null, checkVisit = 0;
const scheduleCache = {drafts:new Map()}, fixCache = new Map(), footerFrom = new Map(), footerRedrawn = new WeakSet();
const manualRequests = new Map(), errors = [], asked = [];
const jobWorkers = new Map(), rotaWorkers = new Map(), checkOwed = new Map(), summaryRevisions = new Map();
const knownRevision = () => known || undefined;
const session = 1, checkAccessEpoch = 0, sessionKey = () => session, CAPABILITY = {COORDINATOR:'coordinator', APPROVER:'approver', AUDITOR:'auditor'};
const permits = () => true, planOnDesk = () => true, closeDock = () => {}, checkViewDraft = () => workspaceId;
const draft = (revision = 1) => ({workspace:{id:'w', status:'draft', revision}});
const wholeRota = async () => draft();
const manualAccess = (press, row) => row?.id === press.id && manualPress === press;
const expireManualPress = press => {press.expired = true;if (manualPress === press) manualPress = null;};
// `during`: what happens while the panel's list is read.
let during = () => {};
const fixListFor = async () => {during();if (failRead) throw new Error('down');return {workspace_id:'w', revision:1, summary:{must:0, could:0}, causes:[]};};
const reportError = e => errors.push(e.message), couldntLoad = s => s, redraw = () => {};
const focusIn = () => () => {}, stopAsking = what => asked.push(what), ringCause = () => {};
const rotaFixGateCheck = () => ({kind:'idle'}), watchGateCheck = () => {}, fixHooks = () => ({}), fixFocusHooks = () => ({});
const fixPanelNodes = () => [], readyStep = () => null, focusedCause = () => null, alive = () => true, redrawAfterPress = (_, run) => run();
const checkStalled = () => false, checkSaid = () => '', checkStarted = 0, startTick = () => {}, el = () => ({}), button = () => ({});
// The docked panel (side_panel.ts dockPanel): `mid` runs inside its synchronous redraw with the close handler of the
// panel it replaces; `docked` is whether a Fix list is docked (what drawFixPanel asks the page).
let docked = false, lastClose = null, mid = null;
const dockPanel = ({onClose, build}) => {const previous = lastClose;lastClose = onClose;mid?.(previous);
  build({body:{replaceChildren() {}, setAttribute() {}, removeAttribute() {}}});};
globalThis.document = {querySelector: s => docked && s.startsWith('.dock-panel.fix-side') ? {} : null};
""" + proof + '\n' + generation + '\n' + draw_fix + r"""
const out = {};
// A failed read, with what changes while it is out.
const fails = async (name, change, {request = null} = {}) => {
  scheduleCache.drafts.set('w', draft());manualRequests.clear();if (request) manualRequests.set('w', request);
  known = 0;summaryRevisions.clear();errors.length = 0;failRead = true;during = change;
  await drawFixPanel();out[name] = errors.length;
  during = () => {};failRead = false;
};
// A request claimed or given back, as app.ts claimCheckRequest and giveBackCheckRequest do it (the generation moves).
const claim = request => {manualRequests.set('w', request);moveCheckGeneration('w');};
const giveBack = () => {manualRequests.delete('w');moveCheckGeneration('w');};
await fails('current', () => {});
await fails('newerHeld', () => {scheduleCache.drafts.set('w', draft(2));});
await fails('newerKnown', () => {known = 2;});
await fails('newerSummary', () => {summaryRevisions.set('w', 2);});
await fails('requestAsked', () => {claim({id:'w', expired:false, restore:new Map()});});
const held = () => ({id:'w', expired:false, restore:new Map()});
let r = held();await fails('requestHeld', () => {}, {request:r});
r = held();await fails('requestReleased', giveBack, {request:r});
r = held();await fails('requestReplaced', () => {giveBack();claim(held());}, {request:r});
r = held();await fails('releasedThenNewer', () => {giveBack();known = 2;}, {request:r});
// v7 review: no request before the read nor after it, but a footer's check asked and answered in between.
await fails('askedAndGivenBack', () => {claim(held());giveBack();});
// The page left and come back to while the read was out (setRoute moves the visit).
await fails('visited', () => {checkVisit++;});
// Closing: a press made beside the panel, then the panel drawn again in place.
const pressed = () => {manualPress = {id:'w', surface:'planner:w', panel:true, expired:false, restore:new Map()};return manualPress;};
scheduleCache.drafts.set('w', draft());fixPanelRota = 'w';docked = false;mid = null;await drawFixPanel();
for (const [name, step] of [
  // The redraw replaces the panel and calls the old one's close, but a Fix list stays docked: not a close.
  ['redrawn', previous => previous(false)],
  // The old panel closes during the redraw and no Fix list is docked once it ends: a real close.
  ['closedMidDraw', previous => {previous(false);docked = false;}],
]) {
  fixPanelRota = 'w';docked = true;asked.length = 0;const press = pressed();mid = step;
  await drawFixPanel(true);mid = null;
  out[name] = {panel:fixPanelRota, expired:press.expired, press:manualPress === press, asked:[...asked]};
}
// A close outside any draw (the person's ×) closes at once.
fixPanelRota = 'w';docked = true;asked.length = 0;const press = pressed();
lastClose(false);
out.closed = {panel:fixPanelRota, expired:press.expired, press:manualPress === press, asked:[...asked]};
console.log(JSON.stringify(out));
""")
    assert got['current'] == 1 and got['requestHeld'] == 1, got  # controls: the draw's own failure is said
    for name in ('newerHeld', 'newerKnown', 'newerSummary', 'requestAsked', 'requestReleased', 'requestReplaced',
                 'releasedThenNewer', 'askedAndGivenBack', 'visited'):
        assert got[name] == 0, (name, got)
    assert got['redrawn'] == {'panel': 'w', 'expired': False, 'press': True, 'asked': []}, got
    assert got['closedMidDraw'] == {'panel': '', 'expired': True, 'press': False, 'asked': ['fix']}, got
    assert got['closed'] == {'panel': '', 'expired': True, 'press': False, 'asked': ['fix']}, got


def test_every_surface_records_the_press_only_from_its_own_current_draw():
    """The footer, the docked panel and the Fix list page record what a press confirms against from the draw they
    paint, through manualAccess (a draft this person may no longer edit expires the press); the page never from a copy
    kept after its whole read failed; and every draw starts by retiring a press whose surface was left."""
    from pathlib import Path

    app = (Path(__file__).resolve().parents[1] / 'apps/web/src/app.ts').read_text(encoding='utf-8')
    assert 'function renderPage(live=false,readsBefore?:number,denied?:unknown){retireManualPress();' in app
    assert "press.surface.startsWith('planner:')&&manualAccess(press,w))" in app
    assert "press.footer=rotaHealth&&(kind==='counts'||kind==='checked')&&fresh&&w.validation_current===true" in app
    assert "press.mounted=data&&!closureReadError&&pageGate.kind==='idle'?{serial:mySerial,root:column," in app
    assert app.count('latestFixPanel=drawFixPanel(') == 2
    assert 'resetManualChecks();saveCheckClock.clear();' in app
    # Every account adoption checks the access a press needs at once; every address read retires a left press.
    assert len(re.findall(r'\bme=account;', app)) == len(re.findall(r'\bme=account;manualAccessRead\(\);', app)) == 4
    assert "routeQuery=known?r.query:new URLSearchParams();\n  retireManualPress();" in app
    # The gate (panel and page) hands its pressed control to the press, with the job it shows (rotaFixGateCheck).
    assert 'checkAgain:(b?:HTMLButtonElement)=>runManualCheck(w,b)}' in app
    # The footer and the gate both look for the job the rota's job list holds, even on a stale, not partial draft,
    # and show only the automatic check of the draft and revision on screen.
    assert 'const partialCheck=!checking&&!stalled&&(serverChecking(w.validation)||!fresh&&!!heldJob);' in app
    assert 'const own=`${w.id}:${w.revision}:`,owned=checkingDraft(w),activeJob=owned&&checkJob?.key===autoCheckKey?checkJob:null;' in app
    assert 'weekHooks.checking=checkingDraft(w)&&draft&&!fresh&&!checkStalled();' in app
    assert "toggle('is-working',!!running&&!liveRunning||checkingDraft(w))" in app
    assert "(latest.kind==='validation'?(checkingDraft(w)?'Checking the rota…'" in app
    assert 'autoChecking&&autoCheckKey.startsWith(`${id}:${d?.workspace.revision}:`)?{checking:' in app
    # Every stopped check's Check again is bound to its own stop; the Fix list's Submit waits for a request on its way.
    assert "const drawn=w!;if(!stop.refused)line.append(button(CHECK_AGAIN,()=>checkAgain(stop,drawn),'secondary small',{'data-check-request':''}))" in app
    assert 'tryAgain:stop.refused?undefined:()=>checkAgain(stop,drawn)}' in app
    # v8 review finding 5: every control that asks for a check of the draft is one a check asked from anywhere holds at
    # once (claimCheckRequest's CHECK_CONTROLS): the gate's Check again (fix_list.ts, stopped or not), the planner
    # footer's Needs a check, and a stopped check's Check again above the grid and in the Fix list footer.
    assert "const CHECK_CONTROLS='.fix-gate .fix-check-again,[data-check-request]';" in app
    assert 'for(const b of document.querySelectorAll<HTMLButtonElement>(CHECK_CONTROLS))holdCheckButton(press,b);' in app
    assert "class:'health-pill warn','data-check-request':''," in app
    assert "staleHealth(health,button(CHECK_AGAIN,retry,'secondary small',{'data-check-request':''}))" in app
    fix_list = (Path(__file__).resolve().parents[1] / 'apps/web/src/fix_list.ts').read_text(encoding='utf-8')
    assert "},'secondary small warn fix-check-again'):null;" in fix_list
    # Every address read and every draw notes the visit: a draft chosen in place (no address read) is another visit.
    assert 'function renderPage(live=false,readsBefore?:number,denied?:unknown){retireManualPress();noteVisit();' in app
    assert "retireManualPress();  // a press made on another page never speaks here, even when no draw comes in between\n  noteVisit();" in app
    # Every check request of a draft goes through one arbitration (v5 findings 2 and 3): the two automatic requests,
    # the press, Submit, the direct check (readiness, a duty's evidence) and a clash's recheck; no other caller.
    assert len(re.findall(r"command(?:<[^>]*>)?\('workspace\.validate'", app)) == 6
    assert app.count('check:()=>directCheck(data.workspace)}') == 1 and app.count('check:()=>directCheck(w),') == 1
    # v7 review: All checks' Check rota (issues.ts) is the same guarded direct check, with no request of its own.
    issues = (Path(__file__).resolve().parents[1] / 'apps/web/src/issues.ts').read_text(encoding='utf-8')
    assert "'workspace.validate'" not in issues and "button('Check rota',()=>h.check(w,reload),'secondary small')" in issues
    # v8 review finding 3: out of date with no pending check, All checks follows a check job its proposal read names
    # (app.ts followCheck), after that read, so its end reads the rota again instead of holding Check rota for good.
    assert issues.index('await loadProposal();') < issues.index(
        'if(!fresh&&!serverChecking(w.validation))h.pendingCheck?.({...data,workspace:w});')
    assert app.count("check:(w,done)=>directCheck(w,'Refresh issues',done),") == 1
    # Never beside a check of the draft already going (checkObserved): the clash's recheck, Submit (and the Fix list's
    # Submit waits for it), the background check; the direct check asks the same in its own body.
    assert '!checkObserved(String(w.id),Number(w.revision))&&(request=claimCheckRequest(w)))' in app
    assert 'if(checkObserved(String(rota),Number(w.revision)))return busy();' in app
    assert 'else if(submit&&w.validation_current!==true&&checkObserved(String(w.id),Number(w.revision)))notYet(submit,checkWait(0),true);' in app
    assert "kind==='validation'&&!checkObserved(String(w.id),Number(w.revision))?claimCheckRequest(w):null;" in app
    assert 'if(submit){const manual=manualRequests.get(w.id);if(manual)holdCheckButton(manual,submit);}' in app
    # Both gate watches pass what their gate is drawn in, so an abandoned watch is dropped (watchGateCheck `root`).
    assert app.count('watchGateCheck(id,d,now.summary,gateCheck,()=>redrawAfterPress(body,()=>{if(alive(body))paint();}),body);') == 1
    assert app.count('watchGateCheck(id,d,s,state,()=>redrawAfterPress(column,()=>{if(alive(column))pageHooks.redraw?.();}),column);') == 1


GATE_SUMMARY = r"""
const gateSummary = {must: 1, could: 0, checking: false, check_status: 'failed', places_filled: 2, places_total: 3,
  places_open: 1, checks_must: 1, checks_could: 0, fairness_checks: 0, acknowledged: 0, submit_blocked: true,
  checked_at: '2026-10-04T09:00:00Z'};
// The real Fix list gate (fix_list.ts fixGate) with Check again wired as rotaFixGateCheck wires it.
const drawGate = checkAgain => {
  const gate = f.fixGate(gateSummary, undefined, undefined, 'submit', {kind: 'stopped', words: 'Check stopped', checkAgain});
  document.body.appendChild(gate);
  return gate.querySelector('.fix-check-again');
};
"""


def gate_node(client_modules, body):
    """The manual check harness over the fake DOM, with the real compiled Fix list gate and its button handler."""
    script = (
        GATE_DOM
        + 'const gateDocument = globalThis.document;\n'
        + f"const f = await import({json.dumps((client_modules / 'fix_list.js').as_uri())});\n"
        + manual_check_harness(client_modules)
        + '\nglobalThis.document = gateDocument;\n'
        + GATE_SUMMARY
        + body
        + '\nprocess.exit(0);'
    )
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stdout + done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_the_gate_handler_and_the_press_share_one_ownership_aware_cleanup(client_modules):
    """A presses the docked panel's real Check again; its request settles and B presses the footer while A still waits
    for its draw. The gate handler's own cleanup never frees a control a later press holds: in either order of
    finishing, only the press holding the gate's control gives it back, and only the newest press says Checked."""
    got = gate_node(client_modules, r"""
const out = {};
const answer = () => ({workspace:{...receipt, validation}, validation});
for (const order of ['A first', 'B first']) {
  calls.length = 0;manualPress = null;manualRequests.clear();routeParts = ['week'];workspaceId = 'w';fixPanelRota = 'w';
  refreshFailed = false;pageFailed = false;document.body.replaceChildren();
  let doneA;
  const btn = drawGate(b => (doneA = runManualCheck(stale(), b)));
  const state = () => [btn.disabled, btn.getAttribute('aria-busy'), btn.hasAttribute('data-check-held')];
  const said = () => calls.filter(c => c.startsWith('Checked')).length;
  const sentA = deferred(), drawA = deferred(), sentB = deferred(), drawB = deferred();
  command = async kind => {calls.push(kind + ':A');await sentA.promise;return answer();};
  refresh = async () => {await drawA.promise;drawn();};
  btn.click();
  await tick();
  const held = state();
  sentA.resolve();await tick();  // A's request settled: A waits for its draw
  command = async kind => {calls.push(kind + ':B');await sentB.promise;return answer();};
  refresh = async () => {await drawB.promise;drawn();};
  const pill = button('health-pill warn', 'Needs a check');
  const doneB = runManualCheck(stale(), pill);  // B presses the footer's Needs a check
  await tick();
  const takenOver = state();
  if (order === 'A first') {
    drawA.resolve();await doneA;await tick();  // A ends, then its gate handler's cleanup runs
    const afterA = [...state(), said()];
    sentB.resolve();drawB.resolve();await doneB;await tick();
    out[order] = {held, takenOver, afterA, end:[...state(), pill.disabled, said(), manualRequests.size]};
  } else {
    sentB.resolve();drawB.resolve();await doneB;await tick();
    const afterB = [...state(), said()];
    // C presses the footer while A still waits for its draw: the gate's control is C's now.
    const sentC = deferred();
    command = async kind => {calls.push(kind + ':C');await sentC.promise;return answer();};
    refresh = async () => {drawn();};
    const doneC = runManualCheck(stale(), button('health-pill warn', 'Needs a check'));
    await tick();
    drawA.resolve();await doneA;await tick();
    const afterA = [...state(), said()];
    sentC.resolve();await doneC;await tick();
    out[order] = {held, takenOver, afterB, afterA, end:[...state(), said(), manualRequests.size]};
  }
  out[order].calls = [...calls];
}
console.log(JSON.stringify(out));
""")
    busy, free = [True, 'true', True], [False, None, False]
    for order in ('A first', 'B first'):
        assert got[order]['held'] == busy, got
        assert got[order]['takenOver'] == busy, got
    assert got['A first']['afterA'] == busy + [0], got  # A's cleanup left B's control busy
    assert got['A first']['end'] == free + [False, 1, 0], got
    assert got['A first']['calls'] == ['workspace.validate:A', 'workspace.validate:B', CHECKED], got
    assert got['B first']['afterB'] == free + [1], got
    assert got['B first']['afterA'] == busy + [1], got  # A's late cleanup left C's control busy
    assert got['B first']['end'] == free + [2, 0], got
    assert got['B first']['calls'] == ['workspace.validate:A', 'workspace.validate:B', CHECKED, 'workspace.validate:C', CHECKED], got


def test_a_shown_job_is_set_aside_only_while_its_press_still_owns_the_check_after_the_proof(client_modules):
    """The real gate's Check again with the queued job it shows: the job is set aside only if, once the worker proof
    is in, the press, its request and its revision still own the draft's check. A later revision known meanwhile or an
    automatic check joined meanwhile leaves the job alone and asks for nothing."""
    got = gate_node(client_modules, r"""
const summary = revision => ({workspace_id:'w', revision, worker_liveness:'running', worker_heartbeat_max_age_seconds:30});
const queued = {id:'shown', workspace_id:'w', status:'queued'};
const out = {};
for (const mode of ['proven', 'newerEdit', 'autoJoined']) {
  calls.length = 0;manualPress = null;manualRequests.clear();jobWorkers.clear();known = 0;checkJob = null;autoChecking = false;
  autoCheckKey = '';routeParts = ['week'];workspaceId = 'w';fixPanelRota = '';refreshFailed = false;pageFailed = false;
  document.body.replaceChildren();
  const proof = deferred();
  readWorkers = (id, row, then, again) => {calls.push('proof:' + id + ':' + !!again);return proof.promise.then(() => {jobWorkers.set(id, summary(1));});};
  takeOverJob = async id => {calls.push('take:' + id);return {cancelled:true, job:{id, status:'cancelled'}};};
  command = async kind => {calls.push(kind);return {workspace:{...receipt, validation}, validation};};
  refresh = async () => {drawn();};
  // The gate shows no job (a stale, not partial draft); only the press's own read finds it.
  liveValidationJob = async () => {calls.push('jobs');return {superseded:false, job:queued};};
  let done;
  const btn = drawGate(b => (done = runManualCheck(stale(), b)));
  btn.click();
  await tick();
  const during = [btn.disabled, btn.hasAttribute('data-check-held')];
  if (mode === 'newerEdit') known = 2;  // a later revision of the draft is known while the proof is read
  if (mode === 'autoJoined') {autoChecking = true;autoCheckKey = 'w:1:fp';checkJob = {id:'auto', key:autoCheckKey, status:'queued', w:stale()};}
  proof.resolve();await done;await tick();
  out[mode] = {calls:[...calls], during, after:[btn.disabled, btn.hasAttribute('data-check-held')]};
}
console.log(JSON.stringify(out));
""")
    assert got['proven']['calls'] == ['jobs', 'proof:shown:true', 'take:shown', 'workspace.validate', CHECKED], got
    assert got['newerEdit']['calls'] == ['jobs', 'proof:shown:true'], got
    assert got['autoJoined']['calls'] == ['jobs', 'proof:shown:true'], got
    for mode in got:
        assert got[mode]['during'] == [True, True] and got[mode]['after'] == [False, False], (mode, got)


def test_the_fix_list_and_all_checks_are_separate_surfaces_through_the_route_and_the_draw(client_modules):
    """Fix list → All checks → Fix list, by address (setRoute) with no draw between, or by a draw of All checks
    (renderPage), retires a press made on the Fix list: back on it, the press never says Checked. A planner visit
    and back does the same, and so does another draft chosen in place on the planner and back (the draft switcher
    sets workspaceId and draws, with no address read: v8 review). Reading the same address again keeps the press.
    A press retired so never refreshes the page in the foreground: its check landed, so the draft is read again
    quietly (rereadDraft)."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    set_route = cut(source, r'\n(function setRoute\(target\) \{.*?\n\})\n')
    render_page = cut(source, r'\n(function renderPage\(.*?)\nasync function drawPage\(')
    got = node(manual_check_harness(client_modules) + r"""
// Addresses split as routes.ts parseRoute splits a plain one (no alias).
const parseRoute = hash => {const [path, search = ''] = hash.replace(/^#/, '').split('?');const [page, ...parts] = path.split('/');
  return {page, parts, query:new URLSearchParams(search)};};
const paths = {home:{}, schedule:{}};
let routeShift = '', shiftLink = null, routeShifts = [], routeTime = '', shortFocusScrolled = false, unknownLink = false;
const departmentToday = () => '2026-10-03', publicationId = '', homeTarget = () => 'home';
const drawPage = async () => {};
""" + set_route + '\n' + render_page + r"""
const out = {moved:{}};
for (const mode of ['same', 'allChecks', 'allChecksDrawn', 'planner', 'draftSwitched']) {
  calls.length = 0;manualPress = null;manualRequests.clear();refreshFailed = false;pageFailed = false;fixPanelRota = '';
  workspaceId = 'w';setRoute(mode === 'draftSwitched' ? '#schedule/week?edit=w' : '#schedule/issues?draft=w');
  // The visit (checkVisit) moves only when the address names another page or draft, never on a reparse or a draw.
  const visit = checkVisit;
  const answer = deferred();
  command = async kind => {calls.push(kind);await answer.promise;return {workspace:{...receipt, validation}, validation};};
  refresh = async () => {calls.push('refresh');drawn();};
  const pending = runManualCheck(stale());
  await tick();
  if (mode === 'same') setRoute('#schedule/issues?draft=w');
  // The draft switcher (schedulePage chooseDraft): workspaceId set and the page drawn, no address read; then back.
  if (mode === 'draftSwitched') {workspaceId = 'x';await renderPage();workspaceId = 'w';await renderPage();}
  if (mode === 'allChecks') {setRoute('#schedule/issues?draft=w&view=checks');setRoute('#schedule/issues?draft=w');}
  if (mode === 'allChecksDrawn') {routeQuery = new URLSearchParams('draft=w&view=checks');await renderPage();routeQuery = new URLSearchParams('draft=w');}
  if (mode === 'planner') {setRoute('#schedule/week?edit=w');setRoute('#schedule/issues?draft=w');}
  const busy = manualRequests.has('w');
  answer.resolve();await pending;
  out[mode] = {calls:[...calls], busy, after:manualRequests.size};
  out.moved[mode] = checkVisit - visit;
}
console.log(JSON.stringify(out));
""")
    assert got['same']['calls'] == ['workspace.validate', 'refresh', CHECKED], got
    for mode in ('allChecks', 'allChecksDrawn', 'planner', 'draftSwitched'):
        # Left, the request still runs (one per draft) but never speaks, even back on the same page, and never asks
        # for a foreground refresh: the draft is read again quietly.
        assert got[mode] == {'calls': ['workspace.validate', 'reread:w:1'], 'busy': True, 'after': 0}, (mode, got)
    # The visit moves when another page or draft is shown: by address, or by a draw (All checks drawn moves it once;
    # its way back is noted by the next address read or draw).
    assert got['moved'] == {'same': 0, 'allChecks': 2, 'allChecksDrawn': 1, 'planner': 2, 'draftSwitched': 2}, got


def test_a_withdrawal_read_by_any_refresh_expires_the_press_before_a_regrant_is_drawn(client_modules):
    """refreshOnce adopts the account before it reads the lists and before its early returns. A withdrawal read by a
    refresh that draws nothing (a reader is busy) or that a regrant's refresh overtakes during its list reads expires
    the press and drops its request then: the regrant's draw never revives it. Access kept keeps the press."""
    from tests.test_client_app_fragments import NO_PRESS, cut, live_state, node
    from tests.test_client_rota_visit import access_rule

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    refresh_once = live_state(source) + cut(source, r'\n(async function refreshOnce\(.*?\n\})\n')
    render_page = cut(source, r'\n(function renderPage\(.*?)\nasync function drawPage\(')
    harness = re.sub(r"const CAPABILITY = \{.*?\}, TERMS = \{.*?\};", '', manual_check_harness(client_modules), count=1)
    harness = harness.replace('(me.roles ?? roles).includes(k)', 'hasAccess(me.roles ?? roles, k)')
    # The real access rule and restart (followAccess, startAgain), so an account read here is withdrawn and given back as
    # in the app. Start-up itself is short: it reads the account and draws.
    start_again = cut(source, r'\n(function startAgain\(said\) \{.*?\n\})\n')
    got = node(access_rule(client_modules) + harness + start_again + r"""
let sourcePublication = '', showsDraft = true, bootAttempt = 0, outlived = null;
const drawForRoles = () => {}, answers = [], stillSaid = () => true, unsentSaves = () => 0, totalOf = () => 0, FROM_BEST = [], SAVE_OUTCOME = {}, sayEnded = () => {}, clearOfflineDuties = () => {}, typedWords = () => [], dropHoverCard = () => {}, closePopover = () => {}, closeDialogs = () => {}, closeDock = () => {};
const forgetSession = () => {me = null;}, clearSessionState = () => {session++;}, el = () => null, note = () => null, root = {replaceChildren() {}};
const allowed = () => true, boot = async () => {me = coordinator;await renderPage();};
let inPlace = false, refreshScopes, refreshSteady = '', refreshChanges = [], accessRead = null, refreshForeground = null, drops = 0;
let refreshSkipped = false, plannerMemo = null, redrawOwed = false, foregroundRender = false;
const savedKinds = new Set(), ME_SCOPES = ['settings', 'access', 'catalogue', 'people'], LIST_SCOPES = ['catalogue', 'people', 'rules', 'access'];
const forgetReads = () => {}, readAfresh = () => {}, redraw = async () => {}, applyDisplay = () => {}, showConnection = () => {};
const loadNavBadges = () => {}, pageStep = () => 'schedule/', refreshRelated = async () => true, refreshRequests = async () => true;
const showStale = () => {}, sessionChanged = () => false;
let accounts = [], busy = false, catalogues = null;
const background = async () => accounts.shift();
const loadCatalogues = () => catalogues ? catalogues.promise : Promise.resolve();
const readerBusy = () => busy;
const draws = [];
const drawPage = async () => {draws.push(manualPress ? 'live' : 'retired');};
""" + NO_PRESS + refresh_once + '\n' + render_page + r"""
const coordinator = {identity_id:'u1', roles:['coordinator']}, withdrawn = {identity_id:'u1', roles:[]};
const out = {};
for (const mode of ['regranted', 'overtaken', 'kept']) {
  calls.length = 0;draws.length = 0;manualPress = null;manualRequests.clear();me = {identity_id:'u1', roles:['coordinator']};roles = ['coordinator'];
  routeParts = ['week'];workspaceId = 'w';fixPanelRota = '';refreshFailed = false;pageFailed = false;busy = false;catalogues = null;
  const answer = deferred();
  command = async kind => {calls.push(kind);await answer.promise;return {workspace:{...receipt, validation}, validation};};
  refresh = async () => {drawn();};
  const pending = runManualCheck(stale());
  await tick();
  if (mode === 'regranted') {
    accounts = [withdrawn];busy = true;await refreshOnce();  // read, but a reader is busy: nothing drawn
    accounts = [coordinator];busy = false;await refreshOnce();  // the regrant is read and drawn
  } else if (mode === 'overtaken') {
    let overtaken = false;
    catalogues = deferred();accounts = [withdrawn];
    const first = refreshOnce(() => overtaken);  // waits for its lists
    await tick();
    const lists = catalogues;catalogues = null;overtaken = true;
    accounts = [coordinator];await refreshOnce();  // the regrant's refresh draws first
    lists.resolve();await first;
  } else {
    accounts = [coordinator];await refreshOnce();
  }
  const busyNow = manualRequests.has('w');
  answer.resolve();await pending;
  out[mode] = {calls:[...calls], draws:[...draws], busy:busyNow, after:manualRequests.size, failed:refreshFailed};
}
console.log(JSON.stringify(out));
""")
    assert got['kept'] == {'calls': ['workspace.validate', CHECKED], 'draws': ['live'], 'busy': True, 'after': 0, 'failed': False}, got
    for mode in ('regranted', 'overtaken'):
        # The withdrawal is said once (startAgain); the press itself never speaks, and no later draw revives it.
        assert got[mode] == {'calls': ['workspace.validate', 'You no longer have access to this rota.'], 'draws': ['retired', 'retired'],
                             'busy': False, 'after': 0, 'failed': False}, (mode, got)


def test_closing_the_docked_panel_never_leaves_the_footer_alone_to_confirm(client_modules):
    """A press beside the planner with the Fix panel docked needs that panel when the result is said. The person
    closes it through its real close handler (drawFixPanel's onClose, which clears fixPanelRota) after the winning
    draws painted it: the footer alone never says Checked. Left open, the same draws say it once."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    draw_fix = cut(source, r'\n(async function drawFixPanel\(force = false\) \{.*?\n\})\n')
    got = node(f"const {{gateBusy}} = await import({json.dumps((client_modules / 'rule_check_api.js').as_uri())});"
               + manual_check_harness(client_modules) + r"""
let fixRefreshing = false, fixClosedMidDraw = null, fixFocus = null, closePanel = null, body = null;
const planOnDesk = () => true, closeDock = () => {}, wholeRota = async () => null, couldntLoad = s => s, redraw = () => {};
const footerFrom = new Map(), footerRedrawn = new WeakSet(), focusIn = () => () => {}, stopAsking = () => {}, ringCause = () => {};
const rotaFixGateCheck = () => ({kind:'idle', words:''}), watchGateCheck = () => {}, fixHooks = () => ({}), fixFocusHooks = () => ({});
const el = () => ({}), fixPanelNodes = () => [], readyStep = () => null, focusedCause = () => null;
const checkSaid = () => '', checkStarted = 0, startTick = () => {};
const fixListFor = async (id, data) => listFor(data.workspace);
const dockPanel = ({onClose, build}) => {closePanel = onClose;body = {isConnected:true, replaceChildren() {}, setAttribute() {}, removeAttribute() {}};build({body});};
""" + draw_fix + r"""
const out = {};
for (const mode of ['open', 'closed', 'closedRefused', 'reopened']) {
  calls.length = 0;manualPress = null;manualRequests.clear();scheduleCache.drafts.clear();routeParts = ['week'];workspaceId = 'w';
  fixPanelRota = 'w';refreshFailed = false;pageFailed = false;
  const answer = deferred();
  let painted = false;
  command = async kind => {calls.push(kind);await answer.promise;return {workspace:{...receipt, validation}, validation};};
  if (mode === 'closedRefused' || mode === 'reopened') {
    // The panel is drawn, the person presses beside it, then closes it before the answer comes.
    scheduleCache.drafts.set('w', {workspace:stale()});
    latestFixPanel = drawFixPanel();await latestFixPanel;
    const pending = runManualCheck(stale());
    await tick();
    closePanel(false);
    if (mode === 'reopened') {fixPanelRota = 'w';latestFixPanel = drawFixPanel();await latestFixPanel;}
    refresh = async () => {scheduleCache.drafts.set('w', {workspace:checked()});drawn();latestFixPanel = drawFixPanel();await latestFixPanel;};
    if (mode === 'closedRefused') answer.reject(new Error('Refused'));else answer.resolve();
    await pending;
    out[mode] = {calls:[...calls], press:manualPress, after:manualRequests.size};
    continue;
  }
  refresh = async () => {
    scheduleCache.drafts.set('w', {workspace:checked()});
    drawn();
    latestFixPanel = drawFixPanel();
    await latestFixPanel;
    painted = manualPress?.mounted?.root === body && manualPress.mounted.panelDraw === fixDraws;
    if (mode === 'closed') closePanel(false);  // the person closes the docked panel
  };
  const pending = runManualCheck(stale());
  await tick();
  answer.resolve();await pending;
  out[mode] = {calls:[...calls], painted, panel:fixPanelRota};
}
console.log(JSON.stringify(out));
""")
    assert got['open'] == {'calls': ['workspace.validate', CHECKED], 'painted': True, 'panel': 'w'}, got
    assert got['closed'] == {'calls': ['workspace.validate'], 'painted': True, 'panel': ''}, got
    # Closed while its request was out: a late refusal is never said; opened again, the press never comes back.
    assert got['closedRefused'] == {'calls': ['workspace.validate'], 'press': None, 'after': 0}, got
    # Reopened, the press stays retired: its landed check reads the draft again quietly, never in the foreground.
    assert got['reopened'] == {'calls': ['workspace.validate', 'reread:w:1'], 'press': None, 'after': 0}, got


def test_cancel_stops_only_the_proven_job_its_control_was_drawn_for(client_modules):
    """The real check line, Cancel and joins: a Cancel is bound to the check key and job it was drawn for and shows
    only once a worker summary read after the join proves the job, queued or running, is this revision's. An old
    control never stops a job joined after it (another key, or the same key's next job); a later revision's job, an
    unproven one, a newer edit or another draft on screen is never stopped."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    parts = '\n'.join([
        cut(source, r'\n(function workerConflict\(.*?\nfunction checkSuperseded\(.*?\n\})\n'),
        cut(source, r'\n(const checkCancelShown = .*?;)\n'),
        cut(source, r'\n(const cancelCheck = .*?\n\};)\n'),
        cut(source, r'\n(const checkLine = .*?\n\};)\n'),
        cut(source, r'\n(const sayCancel = .*?\n\};)\n'),
        cut(source, r'\n(const checkStoppable = .*?\n\};)\n'),
        cut(source, r'\n(function manualAllowed\(.*?\n\})\n'),
    ])
    got = node(f"const {{checkCancellable}} = await import({json.dumps((client_modules / 'rule_check_api.js').as_uri())});" + r"""
let autoChecking = true, autoCheckKey = '', checkJob = null, checkCancelled = '', checkGone = '', checkStarted = 0, checkDueTimer;
let me = {identity_id:'u1'}, viewing = 'w', known = 0, roles = ['coordinator'];
// The person's access, as manualAllowed reads it: a coordinator of a draft they may edit.
const CAPABILITY = {COORDINATOR:'coordinator'}, permits = k => roles.includes(k), editableDraft = row => row.owner !== 'someone else';
const checksEnded = new Map(), jobWorkers = new Map(), rotaWorkers = new Map(), checkOwed = new Map(), fixCache = new Map();
const summaryRevisions = new Map();
const scheduleCache = {drafts:new Map()}, saveCheckClock = new Map();
const knownRevision = () => known || undefined, checkViewDraft = () => viewing, ownSavingNow = () => false;
const stopped = [], proofs = new Map();
const stopJob = async id => {stopped.push(id);}, checkWake = () => {}, redraw = async () => {}, sayCheck = () => {};
const checkSaid = () => 'Checking the rota', checkBoundMs = () => 0, checkDue = () => {};
const readWorkers = (id, w, then) => {proofs.set(id, answer => {jobWorkers.set(id, answer);then();});return Promise.resolve();};
globalThis.window = {clearTimeout() {}, setTimeout() {return 1;}};
// The check line as loading.ts elapsed draws it: a line with its Cancel button.
const lines = [];
const fake = () => ({dataset:{}, hidden:false, isConnected:true, kids:[], handlers:[], parent:null,
  querySelector() {return this.kids[0] || null;}, removeAttribute() {}, setAttribute() {},
  closest(s) {let n = this;while (n && !(s === '[data-check-owner]' && n.dataset.checkOwner !== undefined)) n = n.parent;return n;},
  addEventListener(type, f) {this.handlers.push(f);}, click() {for (const f of this.handlers) f();}});
const elapsed = (said, since, cancel) => {const line = fake(), b = fake();b.parent = line;line.kids.push(b);b.addEventListener('click', cancel);
  lines.push(line);return line;};
globalThis.document = {querySelectorAll: s => s === '[data-check-cancel]' ? lines.map(l => l.kids[0]).filter(b => 'checkCancel' in b.dataset) : []};
""" + parts + r"""
const summary = revision => ({workspace_id:'w', revision, worker_liveness:'running', worker_heartbeat_max_age_seconds:30});
const w1 = {id:'w', status:'draft', revision:1}, w2 = {id:'w', status:'draft', revision:2};
const join = (id, status, key, w) => {autoCheckKey = key;checkStoppable({id, status, created_at:'2026-10-03T07:00:00Z'}, key, w);};
const reset = () => {autoChecking = true;autoCheckKey = '';checkJob = null;checkCancelled = '';viewing = 'w';known = 0;roles = ['coordinator'];
  lines.length = 0;stopped.length = 0;proofs.clear();jobWorkers.clear();};
const cancelOf = line => line.kids[0];
const out = {};
// A running job of this revision: hidden until proven, then it stops exactly that job.
reset();join('j1', 'running', 'w:1:fp', w1);let line = checkLine();
out.running = {before:cancelOf(line).hidden};
proofs.get('j1')(summary(1));
out.running.after = cancelOf(line).hidden;cancelOf(line).click();out.running.stopped = [...stopped];out.running.cancelled = checkCancelled;
// A queued one proven the same way.
reset();join('q1', 'queued', 'w:1:fp', w1);line = checkLine();proofs.get('q1')(summary(1));
cancelOf(line).click();out.queued = [...stopped];
// A later revision's job, or one never proven: hidden, and its Cancel stops nothing.
for (const [name, answer] of [['later', summary(2)], ['unproven', null]]) {
  reset();join('j1', 'running', 'w:1:fp', w1);line = checkLine();if (answer) proofs.get('j1')(answer);
  cancelOf(line).click();cancelCheck('w:1:fp', 'j1');out[name] = {hidden:cancelOf(line).hidden, stopped:[...stopped], cancelled:checkCancelled};
}
// An old control: a newer revision's check joined since (another key).
reset();join('j1', 'running', 'w:1:fp', w1);const old = checkLine();proofs.get('j1')(summary(1));
join('j2', 'running', 'w:2:fp', w2);const current = checkLine();proofs.get('j2')(summary(2));
cancelOf(old).click();const afterOld = [...stopped];cancelOf(current).click();
out.oldKey = {old:cancelOf(old).hidden, afterOld, stopped:[...stopped]};
// An old control: the same key's next job joined since.
reset();join('j1', 'queued', 'w:1:fp', w1);const first = checkLine();proofs.get('j1')(summary(1));
join('j2', 'queued', 'w:1:fp', w1);proofs.get('j2')(summary(1));const next = checkLine();
cancelOf(first).click();const afterFirst = [...stopped];cancelOf(next).click();
out.sameKey = {old:cancelOf(first).hidden, afterOld:afterFirst, stopped:[...stopped]};
// Proven, then a newer edit is known, or another draft is on screen: never stopped.
reset();join('j1', 'running', 'w:1:fp', w1);line = checkLine();proofs.get('j1')(summary(1));known = 2;cancelOf(line).click();
out.newerEdit = [...stopped];
reset();join('j1', 'running', 'w:1:fp', w1);line = checkLine();proofs.get('j1')(summary(1));viewing = 'x';cancelOf(line).click();
out.otherDraft = [...stopped];
// Proven, then the coordinator access is withdrawn (an operator keeps job.cancel), or the draft is no longer theirs:
// hidden once redrawn, and a Cancel still on screen stops nothing.
reset();join('j1', 'running', 'w:1:fp', w1);line = checkLine();proofs.get('j1')(summary(1));roles = ['operator'];
cancelOf(line).click();sayCancel();out.withdrawn = {hidden:cancelOf(line).hidden, stopped:[...stopped], cancelled:checkCancelled};
reset();join('j1', 'running', 'w:1:fp', {...w1, owner:'someone else'});line = checkLine();proofs.get('j1')(summary(1));
cancelOf(line).click();out.notEditable = {hidden:cancelOf(line).hidden, stopped:[...stopped], cancelled:checkCancelled};
console.log(JSON.stringify(out));
""")
    assert got['running'] == {'before': True, 'after': False, 'stopped': ['j1'], 'cancelled': 'w:1:fp'}, got
    assert got['queued'] == ['q1'], got
    for name in ('later', 'unproven'):
        assert got[name] == {'hidden': True, 'stopped': [], 'cancelled': ''}, (name, got)
    assert got['oldKey'] == {'old': True, 'afterOld': [], 'stopped': ['j2']}, got
    assert got['sameKey'] == {'old': True, 'afterOld': [], 'stopped': ['j2']}, got
    assert got['newerEdit'] == [] and got['otherDraft'] == [], got
    for name in ('withdrawn', 'notEditable'):
        assert got[name] == {'hidden': True, 'stopped': [], 'cancelled': ''}, (name, got)


def test_both_shared_callers_of_the_check_stamp_comparator_treat_one_instant_as_equal(client_modules):
    """compareCheckedAt (edit_delta.ts) equates Z and +00:00 spellings and padded or dropped fractions of one instant
    and still orders microseconds. Its two shared callers follow: keepNewerDraft takes the incoming copy on equal
    stamps and the held one when it is newer; applyCheckDelta accepts an equal stamp and refuses an older one."""
    from tests.test_client_app_fragments import node

    got = node(f"const m = await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});" + r"""
const micro = '2026-10-03T07:02:05.654129+00:00', z = '2026-10-03T07:02:05.654129Z', later = '2026-10-03T07:02:05.654130+00:00';
const milli = '2026-10-03T07:02:05.654+00:00', padded = '2026-10-03T07:02:05.654000Z';
const whole = '2026-10-03T07:02:05+00:00', zeros = '2026-10-03T07:02:05.000000Z';
const out = {};
out.compare = [m.compareCheckedAt(micro, z), m.compareCheckedAt(milli, padded), m.compareCheckedAt(whole, zeros),
  Math.sign(m.compareCheckedAt(z, later)), Math.sign(m.compareCheckedAt(later, z)),
  Math.sign(m.compareCheckedAt('2026-10-03T07:02:05.656Z', '2026-10-03T07:02:05.654999+00:00'))];
const draft = (stamp, tag) => ({workspace:{id:'w', revision:1, validation_current:true, validation:{evaluated_at:stamp, fingerprint:'fp'}},
  current_fingerprint:'fp', tag});
out.keep = [m.keepNewerDraft(draft(micro, 'held'), draft(z, 'incoming')).tag, m.keepNewerDraft(draft(later, 'held'), draft(z, 'incoming')).tag,
  m.keepNewerDraft(draft(milli, 'held'), draft(padded, 'incoming')).tag];
const held = stamp => ({workspace:{id:'w', revision:1, validation:{evaluated_at:stamp, fingerprint:'fp', findings:[], coverage:[]}},
  current_fingerprint:'fp'});
const reply = stamp => ({delta:{kind:'complete_check', workspace_id:'w', revision:1, current_fingerprint:'fp', stale:false,
  health:{summary:{}}, validation:{fingerprint:'fp', evaluated_at:stamp, findings:[], coverage:[]}}});
out.apply = [!!m.applyCheckDelta(held(micro), reply(z)), !!m.applyCheckDelta(held(later), reply(z)), !!m.applyCheckDelta(held(milli), reply(padded))];
console.log(JSON.stringify(out));
""")
    assert got == {'compare': [0, 0, 0, -1, 1, 1], 'keep': ['incoming', 'held', 'incoming'], 'apply': [True, False, True]}


def gate_model(client_modules):
    """The real gate model (rotaFixGateCheck) over the automatic check state, stop and job list a test sets."""
    from tests.test_client_app_fragments import cut

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    return (f"const r = await import({json.dumps((client_modules / 'rule_check_api.js').as_uri())});"
            f"const {{hasCheck}} = await import({json.dumps((client_modules / 'planner_logic.js').as_uri())});" + r"""
const {summaryGateCheck, checkUnfinished, CHECK_STOPPED_WHY, CHECK_RESULTS_FAILED, CHECK_RESULTS_LOADING, checkHolds} = r;
const CAPABILITY = {COORDINATOR:'coordinator'}, me = {identity_id:'u1'}, permits = () => true, editableDraft = () => true;
const serverChecking = v => v?.scope === 'command_changes';
let autoChecking = false, autoCheckKey = '', checkJob = null, checkUnstarted = '', checkStop = null, checkCancelled = '';
let checkSync = false, lastJobs = null, checkGone = '';
const jobWorkers = new Map(), rotaWorkers = new Map(), manualRequests = new Map();
const checkStalled = () => false, checkSaid = () => 'Checking the rota', resultsLoading = () => null, retryResults = () => {};
const outcomeData = o => o && o.status !== 'unavailable' ? o.data : undefined;
const runManualCheck = () => {};
globalThis.document = {getElementById: () => null};
const draft = (id, revision) => ({workspace:{id, status:'draft', revision, validation_current:false,
  validation:{fingerprint:'fp1', evaluated_at:'2026-10-03T07:00:00+00:00'}}});
const summary = {must:0, could:0, checking:false, check_status:'succeeded', checked_at:'2026-10-03T07:00:00Z'};
const gate = d => {const s = rotaFixGateCheck(d.workspace.id, d, summary);
  return {kind:s.kind, running:!!s.running, checkAgain:typeof s.checkAgain === 'function'};};
""" + cut(source, r'\n(const jobsOf = .*?;\nconst confirmedJobs = .*?;\nconst heldCheckJob = .*?;)\n') + '\n'
            + cut(source, r'\n(function workerConflict\(.*?\nfunction workerEvidenceFor\(.*?\n\})\n') + '\n'
            + cut(source, r'\n(function rotaFixGateCheck\(.*?\n\})\n') + '\n')


def test_the_gate_shows_only_its_own_drafts_revision_and_any_job_the_rotas_list_holds(client_modules):
    """Draft A's automatic check (or its stop, or its failed start) never shows on draft B's gate, nor on a later revision
    of A. A check job the rota's job list holds for a stale draft whose stored check was left as it was (another tab's
    whole-rota check) is shown waiting or running, never Check again beside it; overdue, Check again hands it over."""
    from tests.test_client_app_fragments import node

    got = node(gate_model(client_modules) + r"""
const out = {};
autoChecking = true;autoCheckKey = 'a:3:fp';checkJob = {id:'ja', key:autoCheckKey, status:'running', since:0, w:{id:'a', revision:3}};
out.auto = {a3:gate(draft('a', 3)), a4:gate(draft('a', 4)), b:gate(draft('b', 1))};
autoChecking = false;autoCheckKey = '';checkJob = null;
checkStop = {rota:'a', revision:3, lead:'The check stopped', cause:'', refused:false};
out.stop = {a3:gate(draft('a', 3)), a4:gate(draft('a', 4))};
checkStop = null;checkUnstarted = 'a:3:fp';
out.unstarted = {a3:gate(draft('a', 3)), b:gate(draft('b', 1))};
checkUnstarted = '';
const listed = (status, created) => {lastJobs = {id:'b', outcome:{status:'loaded', data:{jobs:[
  {id:'jb', kind:'validation', workspace_id:'b', status, created_at:new Date(created).toISOString()}]}}};};
jobWorkers.set('jb', {workspace_id:'b', revision:1, worker_liveness:'running', worker_heartbeat_max_age_seconds:30});
listed('queued', Date.now() - 1000);out.queued = gate(draft('b', 1));
listed('running', Date.now() - 1000);out.running = gate(draft('b', 1));
listed('queued', Date.now() - 120000);out.overdue = gate(draft('b', 1));
// v8 review finding 4: worker evidence of an earlier revision (a rota summary kept from before a save) is no
// evidence: the job is never judged overdue on it, so no Check again is offered beside it.
jobWorkers.set('jb', {workspace_id:'b', revision:0, worker_liveness:'running', worker_heartbeat_max_age_seconds:30});
out.olderJobEvidence = gate(draft('b', 1));
jobWorkers.delete('jb');rotaWorkers.set('b', {workspace_id:'b', revision:0, worker_liveness:'running', worker_heartbeat_max_age_seconds:30});
out.olderRotaEvidence = gate(draft('b', 1));
// A list read before this person's Cancel still says its job is queued: that job no longer counts, another tab's does.
checkGone = 'jb';out.setAside = gate(draft('b', 1));
checkGone = 'another';out.anotherTabs = gate(draft('b', 1));
console.log(JSON.stringify(out));
""")
    stale = {'kind': 'stale', 'running': False, 'checkAgain': True}
    assert got['auto'] == {'a3': {'kind': 'running', 'running': True, 'checkAgain': False}, 'a4': stale, 'b': stale}, got
    assert got['stop'] == {'a3': {'kind': 'stopped', 'running': False, 'checkAgain': True}, 'a4': stale}, got
    assert got['unstarted'] == {'a3': {'kind': 'unstarted', 'running': False, 'checkAgain': True}, 'b': stale}, got
    assert got['queued'] == {'kind': 'waiting', 'running': True, 'checkAgain': False}, got
    assert got['running'] == {'kind': 'running', 'running': True, 'checkAgain': False}, got
    assert got['overdue'] == stale, got
    assert got['olderJobEvidence'] == got['olderRotaEvidence'] == {'kind': 'waiting', 'running': True, 'checkAgain': False}, got
    assert got['setAside'] == stale, got
    assert got['anotherTabs'] == {'kind': 'waiting', 'running': True, 'checkAgain': False}, got


def test_a_status_change_is_said_only_on_its_own_drafts_check_lines_and_gate(client_modules):
    """sayCheck: draft A's check moving from queued to running changes nothing on draft B's page, and on A's page only
    the lines drawn for that very check (and the gate)."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(r"""
let autoCheckKey = 'a:3:fp', viewing = 'b';
const checkViewDraft = () => viewing, checkSaid = () => 'Checking the rota';
const line = owner => ({dataset:{checkLine:'Waiting to check', checkOwner:owner}, childNodes:[{}, {textContent:'Waiting to check · '}],
  querySelector: () => ({setAttribute() {}})});
const gate = (owner, text = 'Waiting to check') => ({dataset:owner ? {checkOwner:owner} : {}, childNodes:[{}, {textContent:text}]});
// A's gate of this check, one drawn for A's earlier revision, and a gate reading a save's results (no check of its own).
const lines = [line('a:3:fp'), line('a:2:fp')], gates = [gate('a:3:fp'), gate('a:2:fp'), gate('', 'Reading the check results')];
globalThis.document = {querySelectorAll: s => s === '[data-check-line]' ? lines : s === '.fix-gate .fix-checking' ? gates : []};
""" + cut(source, r'\n(const sayCheck = .*?\n\};)\n') + r"""
const words = () => [...lines.map(l => l.childNodes[1].textContent), gates[0].childNodes[1].textContent];
sayCheck();const other = words();
viewing = 'a';sayCheck();
console.log(JSON.stringify({other, own:words(), others:gates.slice(1).map(g => g.childNodes[1].textContent)}));
""")
    assert got['other'] == ['Waiting to check · ', 'Waiting to check · ', 'Waiting to check'], got
    assert got['own'] == ['Checking the rota · ', 'Waiting to check · ', 'Checking the rota'], got
    assert got['others'] == ['Waiting to check', 'Reading the check results'], got


def test_check_again_on_a_stopped_check_asks_only_for_its_own_stop(client_modules):
    """checkAgain is bound to the stop it was drawn for: an old control after a newer stop, another draft on screen, a
    check of the draft already asked for, or a later revision asks for nothing and clears nothing; its own stop is asked
    for again, clearing only that revision's automatic state, never another draft's check."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(r"""
let checkStop = null, autoCheckKey = '', checkCancelled = '', checkUnstarted = '', viewing = 'w', known = 0, refreshes = 0;
const checkOwed = new Map(), manualRequests = new Map(), rotaWorkers = new Map(), jobWorkers = new Map(), summaryRevisions = new Map();
const scheduleCache = {drafts:new Map()}, fixCache = new Map(), knownRevision = () => known || undefined;
const checkViewDraft = () => viewing, refresh = async () => {refreshes++;};
// The person's access, as manualAllowed reads it.
const CAPABILITY = {COORDINATOR:'coordinator'}, me = {identity_id:'u1'}, editableDraft = () => true;
let roles = ['coordinator'];
const permits = k => roles.includes(k);
""" + cut(source, r'\n(function workerConflict\(.*?\nfunction checkSuperseded\(.*?\n\})\n') + '\n'
               + cut(source, r'\n(function manualAllowed\(.*?\n\})\n') + '\n'
               + cut(source, r'\n(const checkAgain = .*?\n\};)\n') + r"""
const out = {};
const stop = (revision = 3) => ({rota:'w', revision, lead:'The check stopped', cause:'', refused:false});
const run = (name, setup) => {
  checkOwed.clear();manualRequests.clear();viewing = 'w';known = 0;refreshes = 0;roles = ['coordinator'];
  const mine = stop();checkStop = mine;autoCheckKey = 'w:3:fp';checkUnstarted = 'w:3:fp';checkCancelled = '';
  setup(mine);checkAgain(mine, {id:'w', status:'draft', revision:3});
  out[name] = {owed:checkOwed.get('w')?.revision ?? null, stop:checkStop === null ? null : checkStop === mine ? 'mine' : 'newer',
    key:autoCheckKey, unstarted:checkUnstarted, refreshes};
};
run('own', () => {});
run('replaced', () => {checkStop = stop(4);autoCheckKey = 'w:4:fp';});
run('otherDraft', () => {viewing = 'x';});
run('requested', () => {manualRequests.set('w', {});});
run('later', () => {known = 4;});
run('otherKey', () => {autoCheckKey = 'x:1:fp';checkUnstarted = '';});
// A control drawn before the coordinator access was withdrawn owes nothing (v5 finding 5).
run('withdrawn', () => {roles = [];});
console.log(JSON.stringify(out));
""")
    left = {'owed': None, 'stop': 'mine', 'key': 'w:3:fp', 'unstarted': 'w:3:fp', 'refreshes': 0}
    assert got['own'] == {'owed': 3, 'stop': None, 'key': '', 'unstarted': '', 'refreshes': 1}, got
    assert got['replaced'] == {**left, 'stop': 'newer', 'key': 'w:4:fp'}, got
    assert got['otherDraft'] == left and got['requested'] == left and got['later'] == left, got
    assert got['otherKey'] == {'owed': 3, 'stop': None, 'key': 'x:1:fp', 'unstarted': '', 'refreshes': 1}, got
    assert got['withdrawn'] == left, got


def test_the_stopped_gates_check_again_is_pressed_once_and_waits_for_a_check_on_its_way(client_modules):
    """The real Fix list gate of a stopped check (fix_list.ts fixGate `check_stop`): its Check again is busy once pressed
    (a second press asks nothing), and drawn held while a check of the draft is asked for."""
    got = run_node(client_modules, r"""
const base = {must:1, could:0, checking:false, check_status:'failed', checked_at:'2026-10-04T09:00:00Z'};
let asked = 0;
const draw = running => {const gate = f.fixGate({...base, check_stop:{lead:'The check stopped.', cause:'', tryAgain:() => {asked++;}}},
  undefined, undefined, 'submit', {kind:'stopped', words:'Check stopped', running});document.body.appendChild(gate);return gate.querySelector('button');};
const free = draw(false);
out.before = [free.disabled, free.getAttribute('aria-busy')];
free.click();free.click();
out.pressed = [free.disabled, free.getAttribute('aria-busy'), asked];
const held = draw(true);
held.click();
out.held = [held.disabled, held.getAttribute('aria-busy'), asked];
""")
    assert got == {'before': [False, None], 'pressed': [True, 'true', 1], 'held': [True, 'true', 1]}, got


def test_submit_and_check_again_share_one_check_request_per_draft(client_modules):
    """publishDialog's check before publishing and a manual Check again never run beside each other on one draft: either
    order, the second asks for nothing (a Submit says the rota is already being checked) and the first holds every Check again until it settles. A reset meanwhile frees
    the draft's request at once and stops that Submit after its check: no whole read, review or dialog."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(manual_check_harness(client_modules) + r"""
globalThis.location = {hash:'#schedule/issues?draft=w'};
const sessionChanged = () => false, couldntLoad = s => s;
const rotaWhole = async id => {calls.push('whole:' + id);return {workspace:checked(), current_fingerprint:'fp2'};};
const readRotaReview = async () => {calls.push('review');return null;};
""" + cut(source, r'\n(async function publishDialog\(.*?\n\})\n') + r"""
const out = {};
const submitData = () => ({workspace:stale(), current_fingerprint:'fp2'});
for (const mode of ['pressFirst', 'submitFirst', 'submitAlone', 'submitReset']) {
  calls.length = 0;view = 'schedule';manualPress = null;manualRequests.clear();routeParts = ['issues'];routeQuery = new URLSearchParams('draft=w');
  workspaceId = 'w';fixPanelRota = '';refreshFailed = false;pageFailed = false;session = 1;roles = ['coordinator'];
  const gate = button();onScreen = [gate];
  const answer = deferred();
  command = async (kind, payload) => {calls.push(kind + ':' + payload.reason);await answer.promise;return {workspace:{...receipt, validation}, validation};};
  refresh = async () => {drawn();};
  let first, second;
  if (mode === 'pressFirst') {first = runManualCheck(stale());await tick();second = publishDialog(submitData());}
  else {first = publishDialog(submitData());await tick();if (mode === 'submitFirst') second = runManualCheck(stale());}
  await tick();
  const held = [gate.disabled, manualRequests.size];
  if (mode === 'submitReset') {session = 2;resetManualChecks();}
  answer.resolve();await first;await second;await tick();
  out[mode] = {calls:[...calls], held, after:[gate.disabled, manualRequests.size]};
}
console.log(JSON.stringify(out));
""")
    press, submit = 'workspace.validate:Routine rota check', 'workspace.validate:Check before publishing'
    assert got['pressFirst'] == {'calls': [press, CHECKING, CHECKED], 'held': [True, 1], 'after': [False, 0]}, got
    assert got['submitFirst'] == {'calls': [submit, 'whole:w', 'review'], 'held': [True, 1], 'after': [False, 0]}, got
    assert got['submitAlone'] == got['submitFirst'], got
    # Master ruling (v5 finding 1): a reset while the check is held stops the old Submit before its whole read.
    assert got['submitReset'] == {'calls': [submit], 'held': [True, 1], 'after': [False, 0]}, got


def test_the_gate_spinner_names_only_its_own_check(client_modules):
    """The gate (rotaFixGateCheck) names the check its spinner says (`owner`): this revision's automatic check only,
    never a later revision's gate or a job the rota's list holds; fixGate marks its spinner with it, and a gate drawn
    without one carries no mark, so a status change (sayCheck) leaves it as drawn."""
    from tests.test_client_app_fragments import node

    got = node(gate_model(client_modules) + r"""
const owner = d => rotaFixGateCheck(d.workspace.id, d, summary).owner ?? null;
autoChecking = true;autoCheckKey = 'a:3:fp';checkJob = {id:'ja', key:autoCheckKey, status:'running', since:0, w:{id:'a', revision:3}};
const out = {a3:owner(draft('a', 3)), a4:owner(draft('a', 4))};
autoChecking = false;autoCheckKey = '';checkJob = null;
lastJobs = {id:'b', outcome:{status:'loaded', data:{jobs:[{id:'jb', kind:'validation', workspace_id:'b', status:'running',
  created_at:new Date().toISOString()}]}}};
out.listed = owner(draft('b', 1));
console.log(JSON.stringify(out));
""")
    assert got == {'a3': 'a:3:fp', 'a4': None, 'listed': None}, got
    out = run_node(client_modules, r"""
const base = {must: 0, could: 0, checking: true, check_status: 'running', checked_at: '2026-10-04T09:00:00Z'};
const mark = check => f.fixGate(base, undefined, undefined, 'submit', check).querySelector('.fix-checking')?.attrs?.['data-check-owner'] ?? null;
out.own = mark({kind: 'running', words: 'Checking the rota', running: true, owner: 'a:3:fp'});
out.none = mark({kind: 'running', words: 'Checking the rota', running: true});
""")
    assert out == {'own': 'a:3:fp', 'none': None}, out


def test_auto_check_never_repeats_a_request_on_its_way_nor_replaces_another_drafts_wait(client_modules):
    """autoCheck: a redraw never asks again for the revision a check request of this page is on its way for (Check
    again, Submit, the Auto-schedule panel), yet still joins a real worker's check and checks a later edit. Another
    draft opened while a check waits neither replaces that wait nor is joined, unless a check is owed to it here."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    auto_check = '\n'.join(cut(source, part) for part in (
        r'\n(const followedEnd = .*?;)\n', r'\n(const checkEndWaits = .*?;)\n', r'\n(function autoCheck\([^\n]*\{.*?\n\})\n'))
    got = node(r"""
let burst=null,busy=false;const readerBusy=()=>busy,again={paused:()=>false};
let me={id:'u1'},autoCheckKey='',autoChecking=false,checkExplicit=false,checkStarted=0,checkStop=null,checkCancelled='',
  checkUnstarted='',checkSync=false,checkJob=null,checkDueTimer=0,checkSettleTimer=0,renderSerial=1,renderedSerial=1,
  redrawOwed=false,refreshFailed=false,heldRenderSerial=0,drawFailure=null,checkLost='',plannerMemo=null;
const manualRequests=new Map(),checksEnded=new Set(),checkGone='',checkTaken=new Set(),checkOwed=new Map(),checkSettled=new Map(),
  fixCache=new Map(),saveCheckClock={since:()=>0,clear:()=>{}},scheduleCache={drafts:new Map()},
  serverChecking=v=>v?.scope==='command_changes',workersKnown=()=>true,probeWorkers=()=>{},reprobeWorkers=()=>Promise.resolve(),
  ownSavingNow=()=>false,keepCheckRow=()=>{},forgetReads=()=>{},applyCheckDelta=()=>null,inputsMoved=()=>false,forgetWholeRead=()=>{},
  checkViewDraft=()=>'b',readAfresh=()=>{},adoptCheckActivity=()=>{},checkBusy=()=>false,sayChecked=()=>Promise.resolve(),
  loadNavBadges=()=>Promise.resolve(),say=()=>{},reportError=()=>{},sessionChanged=()=>false,transientRead=()=>false,
  stoppedWords=()=>({lead:'',cause:''}),checkRefused=()=>false,CHECK_AGAIN='Check again',CheckJobStopped=class extends Error {},
  forgetSchedule=()=>{},redraw=()=>Promise.resolve(),rejoinCheck=()=>{};
globalThis.window={clearTimeout(){},setTimeout(){return 0;}};
const runs=[],joins=[],sessionKey=()=>1;
const checkStoppable=(job,key)=>{joins.push(job.id);checkJob={id:job.id,key};};
// The check asked for or followed stays out: its result is not what these cases are about.
const runCheck=(w,key,existing)=>{runs.push(existing?.id??'create');return new Promise(()=>{});};
""" + auto_check + r"""
const draft=(id,revision)=>({workspace:{id,revision,status:'draft',validation:{scope:'command_changes'}},current_fingerprint:'fp'});
const out={};
const run=(name,setup,existing)=>{
  autoCheckKey='';autoChecking=false;checkJob=null;manualRequests.clear();checkOwed.clear();runs.length=0;joins.length=0;
  setup();autoCheck(draft('b',4),existing);
  out[name]={runs:[...runs],joins:[...joins],key:autoCheckKey,job:checkJob?.id??null};
};
const job={id:'jb',status:'running',created_at:'2026-10-03T07:00:00Z'};
run('requested',()=>{manualRequests.set('b',{revision:4});});
run('requestedLaterEdit',()=>{manualRequests.set('b',{revision:3});});
run('requestedWorker',()=>{manualRequests.set('b',{revision:4});},job);
const aWaits=()=>{autoChecking=true;autoCheckKey='a:1:pending';checkJob={id:'ja',key:autoCheckKey};};
run('otherDraftWaits',aWaits);
run('otherDraftWorker',aWaits,job);
run('otherDraftOwedEarlier',()=>{aWaits();checkOwed.set('b',{revision:3});});
run('otherDraftOwed',()=>{aWaits();checkOwed.set('b',{revision:4});});
// The update that this rota's check has ended waits already (onPulse applies it after the draw): it reads the rota again.
const ends=changes=>()=>{burst={changes};busy=false;},end={scope:'workspace',id:'b',job_id:'jb'};
run('endWaits',ends([{scope:'inbox',id:null},end]));
run('endWaitsOwnEdit',()=>{ends([end])();checkOwed.set('b',{revision:4,jobId:'new'});});
run('endWaitsBusy',()=>{ends([end])();busy=true;});
run('endWaitsWorker',ends([end]),job);
run('otherRotaEnds',ends([{...end,id:'a'}]));
run('editWaits',ends([{scope:'workspace',id:'b'}]));
run('unnamedWaits',ends(null));
console.log(JSON.stringify(out));
""")
    asked = {'runs': ['create'], 'joins': [], 'key': 'b:4:pending', 'job': None}
    waits = {'runs': [], 'joins': [], 'key': 'a:1:pending', 'job': 'ja'}
    assert got['requested'] == {'runs': [], 'joins': [], 'key': '', 'job': None}, got
    assert got['requestedLaterEdit'] == asked, got
    assert got['requestedWorker'] == {'runs': ['jb'], 'joins': ['jb'], 'key': 'b:4:pending', 'job': 'jb'}, got
    for name in ('otherDraftWaits', 'otherDraftWorker', 'otherDraftOwedEarlier'):
        assert got[name] == waits, (name, got)
    assert got['otherDraftOwed'] == asked, got
    assert got['endWaits'] == {'runs': [], 'joins': [], 'key': '', 'job': None}, got
    assert got['endWaitsWorker'] == got['requestedWorker'], got
    for name in ('endWaitsOwnEdit', 'endWaitsBusy', 'otherRotaEnds', 'editWaits', 'unnamedWaits'):
        assert got[name] == asked, (name, got)


@pytest.mark.parametrize('before, asked, read', [
    ('', 0, 1),                                                # the update reads the checked rota: no question
    ('again.failed();', 1, 0),                                 # a read failed shortly before; this draw ends the pause
    ('again.failed();seenActivity=6;', 1, 0),                  # the same, and the page knows that activity already
    ("checkSettled.set('jb',Date.now());", 1, 0),              # the result was put in, then an edit made the rota wait again
    ("autoChecking=true;autoCheckKey='b:3:pending';checkJob={id:'jb',key:autoCheckKey};", 1, 1),  # still followed
], ids=['healthy', 'pause', 'pause-known-activity', 'settled', 'followed'])
def test_a_rota_that_waits_for_its_check_is_asked_about_or_read_again(client_modules, before, asked, read):
    """The end of a check waits while the page draws a copy read before it. Either that update reads the rota again or the
    page asks for a check: with neither the page stays on "Waiting to check" and Submit is held."""
    from tests.test_client_app_fragments import cut, live_state, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    parts = live_state(source) + '\n'.join(cut(source, part) for part in (
        r'\n(function mergePulse\(older, newer\) \{.*?\n\})\n', r'\n(const deferPulse = \(pulse\) => \{.*?\};)\n',
        r'\n(const checkEndWaits = .*?;)\n', r'\n(function autoCheck\([^\n]*\{.*?\n\})\n',
        r'\n(async function onPulse\(given\) \{.*?\n\})\n'))
    got = node(f"const {{withoutOwnCheck,hasListChange}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});" + r"""
let me={identity_id:'i',roles:['coordinator'],organisation:{input_revision:1,availability_revision:1}};
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,refreshFailed=false,
  drawFailure=null,deferredPulse=null,seenActivity=5,catalogueDirty=0,inboxPulseKey='',inboxPending=null,burst=null,burstTimer=0,plannerMemo=null,
  autoCheckKey='',autoChecking=false,checkExplicit=false,checkStarted=0,checkStop=null,checkCancelled='',checkUnstarted='',checkSync=false,
  checkJob=null,checkDueTimer=0,checkSettleTimer=0,renderSerial=1,renderedSerial=1,heldRenderSerial=0,checkLost='',booting=false;
const LIST_SCOPES=['catalogue','people','rules','access'],BADGE_SOURCES={},view='schedule',routeParts=[],opsBusy=false,connected=true,refreshSkipped=false,
  manualRequests=new Map(),checksEnded=new Map(),checkGone='',checkTaken=new Set(),checkOwed=new Map(),checkSettled=new Map(),
  fixCache=new Map(),saveCheckClock={since:()=>0,clear(){}},scheduleCache={drafts:new Map()},paths={schedule:{live:['workspace']},home:{live:[]}};
const nothing=()=>{},no=()=>false,savingNow=no,ownSavingNow=no,editingNow=no,readerBusy=no,ownChange=no,heldAlready=no,resuming=no,checkBusy=no,
  sessionChanged=no,inputsMoved=no,sessionKey=()=>1,checkViewDraft=()=>'b',liveNeeds=c=>c.scope==='workspace',
  serverChecking=v=>v?.scope==='command_changes',workersKnown=()=>true,staleAfterOutage=no,
  probeWorkers=nothing,remoteEdit=nothing,applyRemoteEdit=nothing,forgetSchedule=nothing,forgetReads=nothing,forgetDayNumbers=nothing,
  loadNavBadges=nothing,showConnection=(on,e)=>{if(!on)throw e;},redraw=nothing,applyDriftInputs=nothing,noteDriftInputs=nothing,sayLiveChanges=nothing,
  noticeNewVersion=nothing,notifyChangedWhileEditing=nothing,flushPulse=nothing;
const document={visibilityState:'visible',hidden:false,querySelector:()=>null};
globalThis.window={clearTimeout(){},setTimeout(){return 0;}};
let asked=0,read=0;
const runCheck=()=>{asked++;return new Promise(()=>{});},refresh=async()=>{read++;};
const pulse={activity:6,input_revision:1,availability_revision:1,roles:['coordinator']},background=async()=>({...pulse,changes:null});
""" + parts + r"""
burst={...pulse,changes:[{scope:'workspace',id:'b',job_id:'jb'}]};
""" + before + r"""
autoCheck({workspace:{id:'b',revision:4,status:'draft',validation:{scope:'command_changes'}},current_fingerprint:'fp'});  // the page draws its copy
const kept=burst;burst=null;await onPulse(kept);againRead();   // the update is applied, and the draw has gone well
console.log(JSON.stringify([asked,read]));
""")
    assert got == [asked, read]


def test_an_edited_window_read_keeps_the_waiting_check_end_until_drawn(client_modules):
    """While readEdited awaits a colleague's changed sessions, the check finishes and its pulse waits in burst (with its
    300 ms timer already elapsed). onPulse must await redraw() so autoCheck still sees checkEndWaits before finally
    flushes burst to read the checked rota."""
    from tests.test_client_app_fragments import cut, live_state, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    parts = live_state(source) + '\n'.join(cut(source, part) for part in (
        r'\n(function mergePulse\(older, newer\) \{.*?\n\})\n', r'\n(const deferPulse = \(pulse\) => \{.*?\};)\n',
        r'\n(const checkEndWaits = .*?;)\n', r'\n(function autoCheck\([^\n]*\{.*?\n\})\n',
        r'\n(async function onPulse\(given\) \{.*?\n\})\n'))
    got = node(f"const {{withoutOwnCheck,hasListChange}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});" + r"""
let me={identity_id:'i',roles:['coordinator'],organisation:{input_revision:1,availability_revision:1}};
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,refreshFailed=false,
  drawFailure=null,deferredPulse=null,seenActivity=5,catalogueDirty=0,inboxPulseKey='',inboxPending=null,burst=null,burstTimer=0,plannerMemo=null,
  autoCheckKey='',autoChecking=false,checkExplicit=false,checkStarted=0,checkStop=null,checkCancelled='',checkUnstarted='',checkSync=false,
  checkJob=null,checkDueTimer=0,checkSettleTimer=0,renderSerial=1,renderedSerial=1,heldRenderSerial=0,checkLost='',booting=false;
const LIST_SCOPES=['catalogue','people','rules','access'],BADGE_SOURCES={},view='schedule',routeParts=[],opsBusy=false,connected=true,refreshSkipped=false,
  manualRequests=new Map(),checksEnded=new Map(),checkGone='',checkTaken=new Set(),checkOwed=new Map(),checkSettled=new Map(),
  fixCache=new Map(),saveCheckClock={since:()=>0,clear(){}},scheduleCache={drafts:new Map()},paths={schedule:{live:['workspace']},home:{live:[]}};
const nothing=()=>{},no=()=>false,savingNow=no,ownSavingNow=no,editingNow=no,readerBusy=no,ownChange=no,heldAlready=no,resuming=no,checkBusy=no,
  sessionChanged=no,inputsMoved=no,sessionKey=()=>1,checkViewDraft=()=>'b',liveNeeds=c=>c.scope==='workspace',
  serverChecking=v=>v?.scope==='command_changes',workersKnown=()=>true,staleAfterOutage=no,
  probeWorkers=nothing,remoteEdit=nothing,applyRemoteEdit=nothing,forgetSchedule=nothing,forgetReads=nothing,forgetDayNumbers=nothing,
  loadNavBadges=nothing,showConnection=(on,e)=>{if(!on)throw e;},applyDriftInputs=nothing,noteDriftInputs=nothing,sayLiveChanges=nothing,
  noticeNewVersion=nothing,notifyChangedWhileEditing=nothing;
const document={visibilityState:'visible',hidden:false,querySelector:()=>null};
globalThis.window={clearTimeout(){},setTimeout(){return 0;}};
let asked=0,read=0,flushed=Promise.resolve();
const runCheck=()=>{asked++;return new Promise(()=>{});},refresh=async()=>{read++;};
const flushPulse=()=>{burstTimer=0;if(polling||!burst)return;const p=burst;burst=null;flushed=onPulse(p);};
const redraw=async()=>{await Promise.resolve();autoCheck({workspace:{id:'b',revision:4,status:'draft',validation:{scope:'command_changes'}},current_fingerprint:'fp'});};
const editPulse={activity:6,input_revision:1,availability_revision:1,roles:['coordinator'],changes:[{scope:'workspace',id:'b',edit:{revision:4}}]};
const endPulse={activity:7,input_revision:1,availability_revision:1,roles:['coordinator'],changes:[{scope:'workspace',id:'b',job_id:'jb'}]};
const readEdited=async()=>{burst=endPulse;burstTimer=0;return true;};
const background=async()=>({...endPulse,changes:null});
""" + parts + r"""
await onPulse(editPulse);
await flushed;
console.log(JSON.stringify([asked,read]));
""")
    assert got == [0, 1]


def live_lookup(client_modules):
    """The compiled lookup (liveValidationJob); a check this page saw end (checksEnded) is the test's own map."""
    from tests.test_client_app_fragments import cut

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    return cut(source, r'\n(async function liveValidationJob\(.*?\n\})\n') + '\n'


def test_the_live_job_lookup_reads_every_page_of_each_live_status_and_never_trusts_a_moved_reply(client_modules):
    """liveValidationJob (the press's lookup): each live status is asked for by name, every page of it (the list is
    newest first and paged at 100), so a check past the first page is found; a check this page saw end is not live;
    job activity seen during a read reads it again, and three such reads conclude nothing. A job found joins the rota's
    list held from before the read; an older list is dropped; another rota's is left alone."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    lookup = live_lookup(client_modules)
    jobs = cut(source, r'\n(const jobsOf = .*?;\nconst confirmedJobs = .*?;)\n') + '\n'
    got = node(r"""
let seenActivity = 5, lastJobs = null, onRead = () => {}, pages = {};
const checksEnded = new Map(), asked = [];
const freshBackground = async path => {asked.push(path);onRead(path);const q = new URLSearchParams(path.split('?')[1]);
  return pages[q.get('status') + ':' + q.get('offset')] || {jobs:[], has_more:false};};
""" + jobs + lookup + r"""
const w = {id:'w', revision:1};
const others = n => Array.from({length:n}, (_, i) => ({id:'g' + i, kind:'generation', workspace_id:'w', status:'queued'}));
const check = (id, status) => ({id, kind:'validation', workspace_id:'w', status});
const running = {'running:0':{jobs:[check('r', 'running')], has_more:false}};
const reset = (given = {}) => {asked.length = 0;pages = given;onRead = () => {};lastJobs = null;checksEnded.clear();seenActivity = 5;};
const out = {};
reset({'queued:0':{jobs:others(100), has_more:true}, 'queued:100':{jobs:[check('q', 'queued')], has_more:false}});
let found = await liveValidationJob(w);
out.paged = {job:found.job?.id ?? null, superseded:found.superseded, asked:[...asked]};
reset(running);checksEnded.set('r', {id:'r', status:'succeeded'});
found = await liveValidationJob(w);out.ended = found.job?.id ?? null;
reset(running);onRead = () => {seenActivity++;};
found = await liveValidationJob(w);out.moving = {superseded:found.superseded, job:found.job ?? null, reads:asked.length};
reset(running);onRead = () => {if (asked.length === 1) seenActivity++;};
found = await liveValidationJob(w);out.movedOnce = {superseded:found.superseded, job:found.job?.id ?? null, reads:asked.length};
const list = (id, activity) => ({id, outcome:{status:'loaded', data:{jobs:[{id:'p', kind:'generation', status:'succeeded'}], has_more:false}},
  activity, woke:0});
reset(running);lastJobs = list('w', 5);await liveValidationJob(w);out.merged = lastJobs.outcome.data.jobs.map(j => j.id);
reset(running);lastJobs = list('w', 4);await liveValidationJob(w);out.older = lastJobs;
reset(running);lastJobs = list('x', 5);await liveValidationJob(w);out.otherRota = lastJobs.outcome.data.jobs.map(j => j.id);
console.log(JSON.stringify(out));
""")
    page = '/api/jobs?workspace_id=w&status={}&limit=100&offset={}'
    assert got['paged'] == {'job': 'q', 'superseded': False,
                            'asked': [page.format('queued', 0), page.format('queued', 100), page.format('running', 0)]}, got
    assert got['ended'] is None, got
    assert got['moving'] == {'superseded': True, 'job': None, 'reads': 6}, got
    assert got['movedOnce'] == {'superseded': False, 'job': 'r', 'reads': 4}, got
    assert got['merged'] == ['r', 'p'] and got['older'] is None and got['otherRota'] == ['p'], got


def test_a_press_reading_the_jobs_never_checks_beside_a_check_joined_meanwhile(client_modules):
    """runManualCheck with the real lookup (liveValidationJob): an automatic check of the draft joined while the jobs
    are read, with or without a job found, is never checked beside; job activity during every read asks nothing; with
    nothing going and nothing joined, the press asks for its check and says it once."""
    from tests.test_client_app_fragments import node

    lookup = live_lookup(client_modules)
    got = node(manual_check_harness(client_modules) + r"""
let seenActivity = 1, lastJobs = null, onRead = () => {}, pages = {};
const checksEnded = new Map(), jobsOf = d => d?.jobs || [], confirmedJobs = () => undefined;
const freshBackground = async path => {onRead(path);const q = new URLSearchParams(path.split('?')[1]);
  return pages[q.get('status')] || {jobs:[], has_more:false};};
// The compiled lookup in place of the harness's stand-in (its own scope keeps the two names apart).
liveValidationJob = (() => {
""" + lookup + r"""
return liveValidationJob;})();
const joinDuringRead = () => {autoChecking = true;autoCheckKey = 'w:1:pending';checkJob = {id:'q', key:autoCheckKey, status:'queued', w:stale()};};
const out = {};
for (const mode of ['joinedNoJob', 'joinedWithJob', 'moving', 'nothing']) {
  calls.length = 0;manualPress = null;manualRequests.clear();checkJob = null;autoChecking = false;autoCheckKey = '';jobWorkers.clear();
  routeParts = ['week'];roles = ['coordinator'];seenActivity = 1;
  pages = mode === 'joinedWithJob' ? {queued:{jobs:[{id:'q', kind:'validation', workspace_id:'w', status:'queued'}], has_more:false}} : {};
  onRead = path => {if (mode.startsWith('joined') && path.includes('status=running')) joinDuringRead();if (mode === 'moving') seenActivity++;};
  refresh = async () => {calls.push('refresh');drawn();};
  await runManualCheck(stale());
  out[mode] = [...calls];
}
console.log(JSON.stringify(out));
""")
    assert got['joinedNoJob'] == [], got
    assert got['joinedWithJob'] == ['proof:q'], got  # seen queued, then joined meanwhile: never set aside
    assert got['moving'] == ['refresh'], got
    assert got['nothing'] == ['workspace.validate', 'refresh', CHECKED], got


def test_a_check_job_found_going_is_followed_to_its_end(client_modules):
    """followCheckJob: a job found going joins the automatic check's own wait (autoCheck) for the revision it was found
    for. While another draft's check owns that wait (autoCheck keeps it), the job is watched by itself, once, and the
    draft is read again when it ends; leaving the draft or a later revision ends the watch with nothing read. v8 review
    finding 3: a wait that fails proves nothing, so the held job list naming that job going is dropped (the next draw
    reads the jobs afresh) and no check of the draft stays held by it; a list naming another job is kept."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    follow = cut(source, r'\n(const checksFollowed = new Map\(\);\n.*?\nfunction followCheckJob\(.*?\n\})\n')
    got = node(r"""
let checkJob = null, plannerMemo = {id:'w'}, session = 1, viewing = 'w', known = 0, joinAccepted = true;
const scheduleCache = {drafts:new Map()}, fixCache = new Map([['w', {}]]), checksEnded = new Map(), events = [], waits = [];
const DONE_JOB = ['succeeded', 'failed', 'cancelled', 'applied', 'discarded'];
const sessionKey = () => session, checkViewDraft = () => viewing, checkSuperseded = (id, revision) => known > revision;
const autoCheck = (data, job) => {events.push('join:' + job.id + ':' + data.workspace.revision);if (joinAccepted) checkJob = {id:String(job.id)};};
const awaitJob = (job, {stop}) => new Promise((resolve, reject) => {waits.push({job, stop, resolve, reject});});
// The rota's held job list (app.ts lastJobs, jobsOf, confirmedJobs).
let lastJobs = null;
const jobsOf = data => data?.jobs || [];
const confirmedJobs = id => lastJobs?.id === id && lastJobs.outcome.status !== 'unavailable' ? lastJobs.outcome.data : undefined;
const listing = id => ({id:'w', outcome:{status:'loaded', data:{jobs:[{id, kind:'validation', status:'queued'}]}}});
const checkEndedSeen = job => events.push('ended:' + job.id), forgetReads = () => events.push('forget'), forgetWholeRead = () => {};
const refresh = async (quiet, scopes) => {events.push('refresh:' + [...scopes].join());};
const tick = async () => {for (let i = 0; i < 5; i++) await new Promise(r => setImmediate(r));};
""" + follow + r"""
const w = {id:'w', revision:4}, out = {};
scheduleCache.drafts.set('w', {workspace:{id:'w', revision:4}});
followCheckJob('w', w, {id:'j', status:'running'});out.joined = {events:events.splice(0), waits:waits.length};
checkJob = null;joinAccepted = false;
followCheckJob('w', w, {id:'j', status:'running'});followCheckJob('w', w, {id:'j', status:'running'});
out.watched = {events:events.splice(0), waits:waits.length, following:[...checksFollowed].map(([job, watch]) => [job, watch.id])};
waits[0].resolve({id:'j', status:'succeeded'});await tick();
out.ended = {events:events.splice(0), held:scheduleCache.drafts.has('w'), memo:plannerMemo, fix:fixCache.has('w'), following:checksFollowed.size};
followCheckJob('w', w, {id:'k', status:'running'});viewing = 'x';
out.leftStop = waits[1].stop();waits[1].resolve({id:'k', status:'succeeded'});await tick();out.left = events.splice(0);
viewing = 'w';scheduleCache.drafts.set('w', {workspace:{id:'w', revision:5}});
followCheckJob('w', w, {id:'m', status:'running'});out.otherRevision = {events:events.splice(0), stop:waits[2].stop()};
known = 5;out.laterStop = waits[2].stop();
known = 0;scheduleCache.drafts.clear();lastJobs = listing('f');
followCheckJob('w', w, {id:'f', status:'queued'});waits[3].reject(new Error('down'));await tick();
out.failed = {held:lastJobs, following:checksFollowed.has('f'), events:events.splice(0)};
lastJobs = listing('g');
followCheckJob('w', w, {id:'f2', status:'queued'});waits[4].reject(new Error('down'));await tick();
out.otherKept = jobsOf(confirmedJobs('w')).map(j => j.id);
console.log(JSON.stringify(out));
""")
    assert got['joined'] == {'events': ['join:j:4'], 'waits': 0}, got
    # The job watched is the draft's (checkObserved reads it: no other check of the draft is asked beside it).
    assert got['watched'] == {'events': ['join:j:4', 'join:j:4'], 'waits': 1, 'following': [['j', 'w']]}, got
    assert got['ended'] == {'events': ['ended:j', 'forget', 'refresh:workspace'], 'held': False, 'memo': None, 'fix': False,
                            'following': 0}, got
    assert got['leftStop'] is True and got['left'] == [], got
    assert got['otherRevision'] == {'events': [], 'stop': False} and got['laterStop'] is True, got
    assert got['failed'] == {'held': None, 'following': False, 'events': []}, got
    assert got['otherKept'] == ['g'], got


def test_a_stopped_checks_retry_is_taken_once_by_the_fix_list_page(client_modules):
    """Check again on a stopped check (checkAgain) asks for the check on the page drawn next. On the Fix list
    (followCheck) an out-of-date draft with no pending check takes it once, through the one manual press (its lookup,
    ownership and worker checks); an edit's owed check or an older revision's retry asks nothing there, and a declined
    Check again owes nothing. A check job the rota's held list names is followed instead."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    parts = '\n'.join([
        cut(source, r'\n(function workerConflict\(.*?\nfunction checkSuperseded\(.*?\n\})\n'),
        cut(source, r'\n(function manualAllowed\(.*?\n\})\n'),
        cut(source, r'\n(const checkAgain = .*?\n\};)\n'),
        cut(source, r'\n(function followCheck\(id, data\) \{.*?\n\})\n'),
        cut(source, r'\n(const jobsOf = .*?;\nconst confirmedJobs = .*?;\nconst heldCheckJob = .*?;)\n'),
    ])
    got = node(r"""
const CAPABILITY = {COORDINATOR:'coordinator'}, me = {identity_id:'u1'}, permits = () => true, editableDraft = () => true;
let checkStop = null, autoCheckKey = '', checkCancelled = '', checkUnstarted = '', viewing = 'w', workspaceId = 'w', lastJobs = null, checkGone = '';
const checkOwed = new Map(), manualRequests = new Map(), rotaWorkers = new Map(), jobWorkers = new Map(), events = [];
const summaryRevisions = new Map();
const scheduleCache = {drafts:new Map()}, fixCache = new Map(), knownRevision = () => undefined, checkViewDraft = () => viewing;
const refresh = async () => {events.push('refresh');}, serverChecking = v => v?.scope === 'command_changes';
const autoCheck = data => events.push('auto:' + data.workspace.revision);
const clearSettledCheck = () => events.push('settled'), ownSavingNow = () => false, saveCheckClock = {clear() {}};
const runManualCheck = w => {events.push('press:' + w.revision);return Promise.resolve();};
const followCheckJob = (id, w, job) => events.push('follow:' + job.id);
""" + parts + r"""
const stale = revision => ({workspace:{id:'w', status:'draft', revision, validation_current:false, validation:{fingerprint:'fp1'}}});
const stop = revision => ({rota:'w', revision, lead:'The check stopped', cause:'', refused:false});
const out = {};
let mine = stop(3);checkStop = mine;out.accepted = checkAgain(mine, stale(3).workspace);
followCheck('w', stale(3));followCheck('w', stale(3));out.retry = events.splice(0);
mine = stop(3);checkStop = stop(3);out.declined = [checkAgain(mine, stale(3).workspace), checkOwed.has('w'), events.splice(0)];
checkOwed.set('w', {revision:3});followCheck('w', stale(3));
checkOwed.set('w', {revision:2, retry:true});followCheck('w', stale(3));
out.notRetry = events.splice(0);
checkOwed.clear();lastJobs = {id:'w', outcome:{status:'loaded', data:{jobs:[{id:'other', kind:'validation', status:'running'}]}}};
followCheck('w', stale(3));out.held = events.splice(0);
console.log(JSON.stringify(out));
""")
    assert got['accepted'] is True and got['retry'] == ['refresh', 'press:3'], got
    assert got['declined'] == [False, False, []], got
    assert got['notRetry'] == [], got
    assert got['held'] == ['follow:other'], got


def test_a_declined_retry_on_the_stopped_gate_gives_its_control_back(client_modules):
    """The real stopped gate (fix_list.ts fixGate `check_stop`): a Check again the stop declines (`false`) is given back
    at once; an accepted one stays busy; one drawn held while a check is asked for stays held."""
    got = run_node(client_modules, r"""
const base = {must:1, could:0, checking:false, check_status:'failed', checked_at:'2026-10-04T09:00:00Z'};
let answer = false, asked = 0;
const draw = running => {const gate = f.fixGate({...base, check_stop:{lead:'The check stopped.', cause:'', tryAgain:() => {asked++;return answer;}}},
  undefined, undefined, 'submit', {kind:'stopped', words:'Check stopped', running});document.body.appendChild(gate);return gate.querySelector('button');};
const declined = draw(false);declined.click();
out.declined = [declined.disabled, declined.getAttribute('aria-busy'), asked];
declined.click();out.again = asked;
answer = true;const accepted = draw(false);accepted.click();
out.accepted = [accepted.disabled, accepted.getAttribute('aria-busy')];
answer = false;const held = draw(true);held.click();
out.held = [held.disabled, held.getAttribute('aria-busy'), asked];
// v8 review finding 5: a check of the draft asked from anywhere holds it (app.ts CHECK_CONTROLS: fix-check-again);
// a press the stop declines while such a check holds it leaves it held.
let taken = null;
const pressed = f.fixGate({...base, check_stop:{lead:'The check stopped.', cause:'', tryAgain:() => {taken.setAttribute('data-check-held', '');return false;}}},
  undefined, undefined, 'submit', {kind:'stopped', words:'Check stopped', running:false});
document.body.appendChild(pressed);taken = pressed.querySelector('.fix-check-again');taken.click();
out.takenOver = [taken.disabled, taken.getAttribute('aria-busy')];
""")
    assert got == {'declined': [False, None, 1], 'again': 2, 'accepted': [True, 'true'], 'held': [True, 'true', 3],
                   'takenOver': [True, 'true']}, got


def test_the_gate_watch_times_the_job_it_shows_and_repaints_only_when_the_gate_changes(client_modules):
    """watchGateCheck takes the gate's own evidence (rotaFixGateCheck `queued`): the job it shows waiting is timed from
    its own creation with its own worker summary, never from an older queued time in the summary; a bound passed
    repaints only when the gate's state changed (no repaint loop); a worker summary of a later revision ends the watch
    (the draft is read again); with no job shown, the summary's queued check is timed with the rota's workers; one
    watch per rota, and a replaced one does nothing. v8 review finding 4: evidence of an earlier revision (a rota
    summary kept from before a save) never ends the watch: current evidence is asked at once (fresh), then after
    workerRetryMs while it still disagrees, and once it names the gate's revision the bound is timed."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    parts = '\n'.join([
        cut(source, r'\n(function workerConflict\(.*?\nfunction checkSuperseded\(.*?\n\})\n'),
        cut(source, r'\n(function watchGateCheck\(.*?\n\})\n'),
    ])
    got = node(f"const {{checkBoundMs, checkHolds}} = await import({json.dumps((client_modules / 'rule_check_api.js').as_uri())});" + r"""
let shown = null, checkJob = null, gateKind = 'waiting', changes = 0, nextTimer = 0;
const jobWorkers = new Map(), rotaWorkers = new Map(), rotaWorkerTimers = new Map(), checkOwed = new Map(), summaryRevisions = new Map();
const scheduleCache = {drafts:new Map()}, fixCache = new Map(), knownRevision = () => undefined;
const serverChecking = v => v?.scope === 'command_changes', timers = new Map();
globalThis.window = {setTimeout(f, ms) {timers.set(++nextTimer, {f, ms});return nextTimer;}, clearTimeout(t) {timers.delete(t);}};
let proof = null;
const asks = [];
const readWorkers = (id, w, then, fresh) => {asks.push(['job', !!fresh]);jobWorkers.set(id, proof);then();};
const readRotaWorkers = (id, w, then, failed, fresh) => {asks.push(['rota', !!fresh]);rotaWorkers.set(id, proof);then();};
const workerRetryMs = tries => [3000, 10000, 30000][Math.min(tries, 2)];
const rotaFixGateCheck = () => ({kind:gateKind});
// As app.ts clearRotaWorkerTimer: the rota's one watch, its timer cleared.
const clearRotaWorkerTimer = id => {const t = rotaWorkerTimers.get(id);if (t) {window.clearTimeout(t.timer);rotaWorkerTimers.delete(id);}};
// What the gate is drawn in (dom.ts alive: still on the page).
const root = {isConnected:true}, alive = n => !!n && n.isConnected !== false;
""" + parts + r"""
const data = {workspace:{id:'w', revision:1, status:'draft', validation_current:false, validation:{fingerprint:'fp1'}}};
const ago = s => new Date(Date.now() - s * 1000).toISOString();
// The queued job the gate shows waiting (rotaFixGateCheck `queued`).
const hold = created => {shown = {id:'j', kind:'validation', workspace_id:'w', status:'queued', created_at:created};};
const summary = queued => ({must:0, could:0, checking:true, check_status:'queued', check_queued_at:queued});
const watch = s => watchGateCheck('w', data, s, {kind:'waiting', ...(shown ? {queued:shown} : {})}, () => {changes++;}, root);
const seconds = () => [...timers.values()].map(t => Math.round(t.ms / 1000));
const reset = () => {changes = 0;timers.clear();rotaWorkerTimers.clear();jobWorkers.clear();rotaWorkers.clear();gateKind = 'waiting';
  shown = null;proof = {workspace_id:'w', revision:1, worker_liveness:'running', worker_heartbeat_max_age_seconds:30};};
const out = {};
reset();hold(ago(1));watch(summary(ago(600)));out.newJob = {changes, timers:seconds(), job:rotaWorkerTimers.get('w')?.job ?? null};
// The gate left the page while its bound was timed: the watch is dropped at its next step (no timer, no kept proof).
root.isConnected = false;[...timers.values()][0].f();root.isConnected = true;
out.abandoned = {changes, timers:timers.size, watching:rotaWorkerTimers.has('w')};
reset();hold(ago(120));watch(summary(ago(600)));out.sameKind = {changes, timers:timers.size};
reset();hold(ago(120));gateKind = 'stale';watch(summary(ago(600)));out.changed = {changes, timers:timers.size};
reset();hold(ago(1));proof = {...proof, revision:2};watch(summary(ago(1)));out.conflict = {changes, timers:timers.size};
reset();watch(summary(ago(10)));out.summaryOnly = seconds();
reset();hold(ago(1));watch(summary(ago(1)));const first = [...timers.values()][0];watch(summary(ago(1)));
gateKind = 'stale';first.f();out.replaced = {changes, timers:timers.size};
for (const shownJob of [true, false]) {
  reset();if (shownJob) hold(ago(1));proof = {...proof, revision:0};asks.length = 0;watch(summary(ago(1)));
  const older = {changes, timers:seconds(), asks:asks.splice(0)};
  // Its retry (none if the watch gave up): the evidence now names the gate's revision.
  proof = {...proof, revision:1};const retry = [...timers.entries()][0];if (retry) {timers.delete(retry[0]);retry[1].f();}
  out[shownJob ? 'olderJob' : 'olderRota'] = {older, current:{changes, timers:seconds(), asks:asks.splice(0)}};
}
console.log(JSON.stringify(out));
""")
    # Its bound from the job's own creation; the watch names the job whose proof it keeps (readWorkers never forgets it).
    assert got['newJob'] == {'changes': 0, 'timers': [29], 'job': 'j'}, got
    assert got['abandoned'] == {'changes': 0, 'timers': 0, 'watching': False}, got
    assert got['sameKind'] == {'changes': 0, 'timers': 0}, got
    assert got['changed'] == {'changes': 1, 'timers': 0}, got
    assert got['conflict'] == {'changes': 0, 'timers': 0}, got
    assert got['summaryOnly'] == [20], got
    assert got['replaced'] == {'changes': 0, 'timers': 1}, got
    for kind, bound in (('job', 29), ('rota', 29)):
        seen = got['olderJob' if kind == 'job' else 'olderRota']
        assert seen['older'] == {'changes': 0, 'timers': [3], 'asks': [[kind, False], [kind, True]]}, got
        assert seen['current'] == {'changes': 0, 'timers': [bound], 'asks': [[kind, True]]}, got


def test_direct_checks_and_check_again_share_one_check_request_per_draft(client_modules):
    """directCheck (Auto-schedule's readiness, a duty's requirement evidence) and a manual Check again never run beside
    each other on one draft: either order, the second asks for nothing; the direct check holds every Check again and
    gives them back when its answer lands, refused or not."""
    from tests.test_client_app_fragments import node

    got = node(manual_check_harness(client_modules) + r"""
const out = {};
// The rota's held job list names no check job (app.ts heldCheckJob).
const heldCheckJob = () => undefined;
for (const mode of ['pressFirst', 'directFirst', 'directRefused']) {
  calls.length = 0;manualPress = null;manualRequests.clear();routeParts = ['week'];fixPanelRota = '';session = 1;roles = ['coordinator'];
  const gate = button();onScreen = [gate];
  const answer = deferred();
  command = async (kind, payload) => {calls.push(kind + ':' + payload.reason);await answer.promise;
    if (mode === 'directRefused') throw new Error('Refused');return {workspace:{...receipt, validation}, validation};};
  refresh = async () => {calls.push('refresh');drawn();};
  let first;
  if (mode === 'pressFirst') {first = runManualCheck(stale());await tick();directCheck(stale());}
  else {directCheck(stale());await tick();first = runManualCheck(stale());}
  await tick();
  const held = [gate.disabled, manualRequests.size];
  answer.resolve();await first;await tick();
  out[mode] = {calls:[...calls], held, after:[gate.disabled, manualRequests.size]};
}
console.log(JSON.stringify(out));
""")
    check = 'workspace.validate:Routine rota check'
    assert got['pressFirst'] == {'calls': [check, 'refresh', CHECKED], 'held': [True, 1], 'after': [False, 0]}, got
    assert got['directFirst'] == {'calls': [check, 'refresh'], 'held': [True, 1], 'after': [False, 0]}, got
    assert got['directRefused'] == {'calls': [check, 'error:Refused'], 'held': [True, 1], 'after': [False, 0]}, got


def test_a_submit_whose_check_request_is_lost_stops_and_says_nothing_late(client_modules):
    """publishDialog's check before publishing (v5 finding 1): losing its request, the session or the coordinator
    access while the check is held stops the old Submit before its whole read, even on the same draft and after a
    regrant; a reset or a withdrawal during the whole read or the review read stops it before the review or the dialog.
    A late answer, failure or Retry of a stopped Submit is never said; a current one still fails aloud, and the valid
    flow opens its dialog. A replacement request (a press after a reset) keeps its own hold, whichever answer lands
    first."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(manual_check_harness(client_modules) + r"""
globalThis.location = {hash:'#schedule/issues?draft=w'};
const sessionChanged = () => false, couldntLoad = s => s;
let whole = null, review = null;
const rotaWhole = async id => {calls.push('whole:' + id);if (whole) await whole.promise;return {workspace:checked(), current_fingerprint:'fp2'};};
// The review's Fix list is the check the Submit asked for (its receipt: revision 1, fp2, the same stamp).
const readRotaReview = async () => {calls.push('review');if (review) await review.promise;return {o:{conflict:null, drafts:[]}, fix:listFor(checked())};};
const formDialog = () => calls.push('dialog');
""" + cut(source, r'\n(async function publishDialog\(.*?\n\})\n') + r"""
const out = {};
const submitData = () => ({workspace:stale(), current_fingerprint:'fp2'});
const coordinator = {identity_id:'u1', roles:['coordinator']}, withdrawn = {identity_id:'u1', roles:[]};
// The account adopted again, as refreshOnce and boot do (me=account;manualAccessRead()).
const adopt = account => {me = account;manualAccessRead();};
const regrant = () => {adopt(withdrawn);adopt(coordinator);};
const reset = () => {session++;resetManualChecks();};
const begin = () => {
  calls.length = 0;view = 'schedule';manualPress = null;manualRequests.clear();routeParts = ['issues'];routeQuery = new URLSearchParams('draft=w');
  workspaceId = 'w';fixPanelRota = '';refreshFailed = false;pageFailed = false;session = 1;whole = null;review = null;
  location.hash = '#schedule/issues?draft=w';refresh = async () => {drawn();};adopt(coordinator);
  const gate = button();onScreen = [gate];return gate;
};
// The page left (another address), or left and come back to (setRoute moves the visit: checkVisit).
const leave = () => {view = 'people';}, visit = () => {checkVisit++;};
// `during`: the step a change lands in (the held check, the whole read, the review read); `fail`: that step fails.
const run = async (name, {during = 'check', change = () => {}, fail = false} = {}) => {
  const gate = begin();
  const answer = deferred();
  if (during === 'whole') whole = deferred();
  if (during === 'review') review = deferred();
  command = async (kind, payload) => {calls.push(kind + ':' + payload.reason);await answer.promise;
    if (fail && during === 'check') throw new Error('Refused');return {workspace:{...receipt, validation}, validation};};
  const submitted = publishDialog(submitData()).then(() => 'done', e => 'threw:' + e.message);
  await tick();
  if (during === 'check') change();
  answer.resolve();await tick();
  const step = during === 'whole' ? whole : during === 'review' ? review : null;
  if (step) {change();if (fail) step.reject(new Error('Down'));else step.resolve();}
  const ended = await submitted;  // what the Submit did after its last read landed is part of what it said
  out[name] = {calls:[...calls], ended, after:[gate.disabled, manualRequests.size]};
};
await run('valid');
await run('failed', {fail:true});
await run('reset', {change:reset});
await run('resetFailed', {change:reset, fail:true});
await run('regranted', {change:regrant});
await run('regrantedFailed', {change:regrant, fail:true});
await run('wholeReset', {during:'whole', change:reset});
await run('wholeRegranted', {during:'whole', change:regrant});
await run('wholeResetFailed', {during:'whole', change:reset, fail:true});
await run('wholeFailed', {during:'whole', fail:true});
await run('reviewReset', {during:'review', change:reset});
await run('reviewRegranted', {during:'review', change:regrant});
await run('reviewResetFailed', {during:'review', change:reset, fail:true});
await run('reviewFailed', {during:'review', fail:true});
// v7 review: a check or whole read that fails after the page was left says nothing; come back to, only that it stopped.
await run('leftFailed', {change:leave, fail:true});
await run('visitedFailed', {change:visit, fail:true});
await run('wholeLeftFailed', {during:'whole', change:leave, fail:true});
await run('wholeVisitedFailed', {during:'whole', change:visit, fail:true});
// A replacement: after a reset meanwhile, Check again on the same draft asks for its own check (a new request).
for (const order of ['oldFirst', 'newFirst']) {
  const gate = begin();
  const old = deferred(), fresh = deferred();
  command = async (kind, payload) => {calls.push(kind + ':' + payload.reason);
    await (payload.reason === 'Check before publishing' ? old : fresh).promise;return {workspace:{...receipt, validation}, validation};};
  const submitted = publishDialog(submitData());
  await tick();
  reset();
  const pressed = runManualCheck(stale());
  await tick();
  const replacement = manualRequests.get('w'), steps = [];
  const look = () => steps.push([gate.disabled, !!replacement && manualRequests.get('w') === replacement, manualRequests.size]);
  if (order === 'oldFirst') {old.resolve();await submitted;await tick();look();fresh.resolve();await pressed;await tick();look();}
  else {fresh.resolve();await pressed;await tick();look();old.resolve();await submitted;await tick();look();}
  out[order] = {calls:[...calls], steps};
}
console.log(JSON.stringify(out));
""")
    submit, press = 'workspace.validate:Check before publishing', 'workspace.validate:Routine rota check'
    free = [False, 0]
    assert got['valid'] == {'calls': [submit, 'whole:w', 'review', 'dialog'], 'ended': 'done', 'after': free}, got
    assert got['failed'] == {'calls': [submit], 'ended': 'threw:Refused', 'after': free}, got
    for mode in ('reset', 'resetFailed', 'regranted', 'regrantedFailed'):
        assert got[mode] == {'calls': [submit], 'ended': 'done', 'after': free}, (mode, got)
    for mode in ('wholeReset', 'wholeRegranted', 'wholeResetFailed'):
        assert got[mode] == {'calls': [submit, 'whole:w'], 'ended': 'done', 'after': free}, (mode, got)
    assert got['wholeFailed'] == {'calls': [submit, 'whole:w'], 'ended': 'threw:Down', 'after': free}, got
    for mode in ('reviewReset', 'reviewRegranted', 'reviewResetFailed'):
        assert got[mode] == {'calls': [submit, 'whole:w', 'review'], 'ended': 'done', 'after': free}, (mode, got)
    assert got['reviewFailed'] == {'calls': [submit, 'whole:w', 'review', 'the rota’s checks'], 'ended': 'done', 'after': free}, got
    assert got['leftFailed'] == {'calls': [submit], 'ended': 'done', 'after': free}, got
    assert got['wholeLeftFailed'] == {'calls': [submit, 'whole:w'], 'ended': 'done', 'after': free}, got
    # Back on the page, the person is told their Submit did not go on.
    assert got['visitedFailed'] == {'calls': [submit, CHANGED], 'ended': 'done', 'after': free}, got
    assert got['wholeVisitedFailed'] == {'calls': [submit, 'whole:w', CHANGED], 'ended': 'done', 'after': free}, got
    # The old Submit gives back only its own holds: the replacement keeps the draft's request and the control.
    assert got['oldFirst'] == {'calls': [submit, press, CHECKED], 'steps': [[True, True, 1], [False, False, 0]]}, got
    assert got['newFirst'] == {'calls': [submit, press, CHECKED], 'steps': [[False, False, 0], [False, False, 0]]}, got


def test_a_submit_opens_its_dialog_only_for_the_very_check_it_asked_for(client_modules):
    """v6 blocker 1, v7 review: publishDialog's check before publishing has a receipt (the revision it was asked at,
    its fingerprint, scope and stamp). A check never moves the revision (planning.py lifecycle), so an answer naming
    another revision is no receipt. The whole read and the review's Fix list must both be that check: a save made
    elsewhere since (a later revision read by the whole read or the review, or known first, in either order) or an
    answer with no receipt opens no dialog, reads the page again and says to press again. A Submit stopped meanwhile by a
    reset, a withdrawal even regranted or a page left says nothing at all: no dialog, Retry, error or refresh. Stopped on
    this rota (the page left and come back to, another check request of the draft asked while its review was read, held
    or finished, refused or not, the draft no longer the person's) it only says so: a press never ends in silence. A Submit never asks for a check beside one of the draft already going. A redraw of the
    same visit is no reason to stop."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(manual_check_harness(client_modules) + r"""
globalThis.location = {hash:'#schedule/issues?draft=w'};
const sessionChanged = () => false, couldntLoad = s => s;
let whole = null, review = null, wholeRow = null, reviewList = null, reviewFails = false;
const rotaWhole = async id => {calls.push('whole:' + id);if (whole) await whole.promise;return {workspace:wholeRow, current_fingerprint:'fp2'};};
const readRotaReview = async () => {calls.push('review');if (review) await review.promise;if (reviewFails) throw new Error('Down');
  return {o:{conflict:null, drafts:[]}, fix:reviewList};};
const formDialog = () => calls.push('dialog');
""" + cut(source, r'\n(async function publishDialog\(.*?\n\})\n') + r"""
const out = {};
const coordinator = {identity_id:'u1', roles:['coordinator']}, withdrawn = {identity_id:'u1', roles:[]};
const adopt = account => {me = account;manualAccessRead();};
const reset = () => {session++;resetManualChecks();};
// `accepted`: the revision the check's answer names (only the revision asked, 1, is a receipt); `row`, `list`: what
// the whole read and the review's Fix list say; `whileWhole`, `whileReview`: what happens while that read is out;
// `fails`: the review fails.
const run = async (name, {accepted = 1, row, list, reply, whileWhole, whileReview, fails = false} = {}) => {
  calls.length = 0;view = 'schedule';manualPress = null;manualRequests.clear();routeParts = ['issues'];routeQuery = new URLSearchParams('draft=w');
  workspaceId = 'w';session = 1;known = 0;summaryRevisions.clear();location.hash = '#schedule/issues?draft=w';adopt(coordinator);
  refresh = async () => {calls.push('refresh');};
  wholeRow = row ?? checked(accepted);reviewList = list ?? listFor(checked(accepted));reviewFails = fails;
  whole = whileWhole ? deferred() : null;review = whileReview ? deferred() : null;
  receipt = {id:'w', revision:accepted};
  command = async kind => {calls.push(kind);return reply ?? {workspace:{...receipt, validation}, validation};};
  const submitted = publishDialog({workspace:stale(), current_fingerprint:'fp2'}).then(() => 'done', e => 'threw:' + e.message);
  await tick();
  if (whole) {whileWhole();whole.resolve();await tick();}
  if (review) {whileReview();review.resolve();}
  const ended = await submitted;  // what the Submit did after its last read landed is part of what it said
  out[name] = {calls:[...calls], ended, after:manualRequests.size};
};
// Controls: the check answered at the revision asked opens the dialog; a redraw of the same visit does not stop it.
await run('asked');
await run('sameVisitRedraw', {whileReview:() => {location.hash = '#schedule/issues?draft=w&view=checks';drawn();}});
await run('reviewFailed', {fails:true});
// No receipt: an answer naming another revision than the one asked (a check never moves it), or none at all.
await run('otherRevisionReply', {accepted:2});
// Superseded: read by the whole read, by the review, or known first (before or during the review read).
await run('wholeNewer', {row:checked(3)});
await run('wholeNotCurrent', {row:{...checked(1), validation_current:false}});
await run('wholeOtherStamp', {row:checked(1, {evaluated_at:'2026-10-03T07:09:00+00:00'})});
await run('reviewNewer', {list:listFor(checked(3))});
await run('reviewOtherStamp', {list:listFor(checked(1, {evaluated_at:'2026-10-03T07:09:00+00:00'}))});
await run('knownBeforeReview', {whileWhole:() => {known = 3;}});
await run('knownDuringReview', {whileReview:() => {known = 3;}});
await run('summaryDuringReview', {whileReview:() => {summaryRevisions.set('w', 3);}});
await run('reviewFailedSuperseded', {whileReview:() => {known = 3;}, fails:true});
await run('noReceipt', {reply:{validation}});
// Stopped: nothing at all is said, superseded or not.
await run('resetDuringWhole', {row:checked(3), whileWhole:reset});
await run('resetDuringReview', {whileReview:() => {reset();known = 3;}});
await run('regrantedDuringReview', {whileReview:() => {adopt(withdrawn);adopt(coordinator);known = 3;}});
await run('notOwnDuringReview', {whileReview:() => {wholeRow.owner = 'someone else';}});
await run('notOwnReviewFailed', {whileReview:() => {wholeRow.owner = 'someone else';}, fails:true});
await run('leftDuringReview', {whileReview:() => {view = 'people';known = 3;}});
// v7 review: the Submit gave its request back before its review read; another check request of the draft (a press, a
// direct check) asked meanwhile, still held, or of the same revision and finished, in either order with the review,
// refused or not, or the page left and come back to: nothing is said for the old review.
const overlap = () => claimCheckRequest(stale()), finished = () => releaseManualCheck(claimCheckRequest(stale()));
await run('overlapHeld', {whileReview:overlap});
await run('overlapFinished', {whileReview:finished});
await run('overlapFinishedReviewFailed', {whileReview:finished, fails:true});
await run('overlapHeldReviewFailed', {whileReview:overlap, fails:true});
await run('visitedDuringReview', {whileReview:() => {checkVisit++;}});
await run('visitedDuringWhole', {whileWhole:() => {checkVisit++;}});
// A check of the draft already going (the automatic check, a job the rota's list holds or this page follows).
checkObserved = () => true;await run('observed');checkObserved = (id, revision) => autoCheckOwns(id, revision);
console.log(JSON.stringify(out));
""")
    check, whole, review = 'workspace.validate', 'whole:w', 'review'
    opened = {'calls': [check, whole, review, 'dialog'], 'ended': 'done', 'after': 0}
    for name in ('asked', 'sameVisitRedraw'):
        assert got[name] == opened, (name, got)
    assert got['reviewFailed'] == {'calls': [check, whole, review, 'the rota’s checks'], 'ended': 'done', 'after': 0}, got
    for name in ('otherRevisionReply', 'wholeNewer', 'wholeNotCurrent', 'wholeOtherStamp', 'knownBeforeReview', 'noReceipt'):
        assert got[name] == {'calls': [check, whole, 'refresh', CHANGED], 'ended': 'done', 'after': 0}, (name, got)
    for name in ('reviewNewer', 'reviewOtherStamp', 'knownDuringReview', 'summaryDuringReview', 'reviewFailedSuperseded'):
        assert got[name] == {'calls': [check, whole, review, 'refresh', CHANGED], 'ended': 'done', 'after': 0}, (name, got)
    assert got['resetDuringWhole'] == {'calls': [check, whole], 'ended': 'done', 'after': 0}, got
    assert got['visitedDuringWhole'] == {'calls': [check, whole, CHANGED], 'ended': 'done', 'after': 0}, got
    for name in ('resetDuringReview', 'regrantedDuringReview', 'leftDuringReview'):
        assert got[name] == {'calls': [check, whole, review], 'ended': 'done', 'after': 0}, (name, got)
    for name in ('overlapFinished', 'overlapFinishedReviewFailed', 'visitedDuringReview'):
        assert got[name] == {'calls': [check, whole, review, CHANGED], 'ended': 'done', 'after': 0}, (name, got)
    for name in ('notOwnDuringReview', 'notOwnReviewFailed'):
        assert got[name] == {'calls': [check, whole, review, 'This action is no longer available.'], 'ended': 'done', 'after': 0}, (name, got)
    for name in ('overlapHeld', 'overlapHeldReviewFailed'):  # the other request still holds the draft
        assert got[name] == {'calls': [check, whole, review, CHANGED], 'ended': 'done', 'after': 1}, (name, got)
    assert got['observed'] == {'calls': [CHECKING], 'ended': 'done', 'after': 0}, got


def test_a_dropped_request_gives_its_held_controls_back_at_once(client_modules):
    """v8 review finding 5: a reset or a withdrawn coordinator access drops the press's request and gives back the
    controls it holds at once (enabled, no longer busy or held), never only when its answer lands, which may never
    come. The surfaces it drew busy are left to the draw that follows (no repaint from the drop), and its late answer
    neither speaks nor repaints. Access kept keeps the controls held until the answer."""
    from tests.test_client_app_fragments import node

    got = node(manual_check_harness(client_modules) + r"""
const coordinator = {identity_id:'u1', roles:['coordinator']}, withdrawn = {identity_id:'u1', roles:[]};
const adopt = account => {me = account;manualAccessRead();};
const out = {};
for (const mode of ['withdrawn', 'reset', 'kept']) {
  calls.length = 0;manualPress = null;manualRequests.clear();routeParts = ['week'];workspaceId = 'w';fixPanelRota = '';
  session = 1;refreshFailed = false;pageFailed = false;adopt(coordinator);
  const gate = button();onScreen = [gate];
  const answer = deferred(), repaints = [];
  command = async kind => {calls.push(kind);await answer.promise;return {workspace:{...receipt, validation}, validation};};
  refresh = async () => {drawn();};
  const pending = runManualCheck(stale());
  await tick();
  // A docked panel drawn busy while the request is out (drawFixPanel: restore.set(body, paint)).
  manualRequests.get('w').restore.set({isConnected:true}, () => repaints.push('panel'));
  if (mode === 'withdrawn') adopt(withdrawn);
  if (mode === 'reset') {session = 2;resetManualChecks();}
  const now = [gate.disabled, gate.attrs['aria-busy'] ?? null, 'data-check-held' in gate.attrs, [...repaints], manualRequests.size];
  answer.resolve();await pending;await tick();
  out[mode] = {now, end:[gate.disabled, [...repaints]], calls:[...calls]};
}
console.log(JSON.stringify(out));
""")
    for mode in ('withdrawn', 'reset'):
        assert got[mode] == {'now': [False, None, False, [], 0], 'end': [False, []], 'calls': ['workspace.validate']}, (mode, got)
    assert got['kept'] == {'now': [True, 'true', True, [], 1], 'end': [False, ['panel']], 'calls': ['workspace.validate', CHECKED]}, got


def test_a_submits_retry_is_the_same_submit_and_a_newer_revision_silences_its_late_failure(client_modules):
    """v8 review finding 2. The review read's Retry is the same Submit (its generation and receipt), never a new one
    that would skip its check (the fingerprint already current) and match nothing: pressed after another check request
    of the draft (one of the same revision, finished or still on its way) it reads nothing, opens nothing and says so; pressed
    with nothing in between it reads the review again and opens the dialog. A failure of its own check or whole read
    is said only while no later revision is known. A list with the receipt's stamp while another check of the draft runs
    opens no dialog, says a check is running and reads the page again; one only waiting for the worker holds nothing up."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(manual_check_harness(client_modules) + r"""
globalThis.location = {hash:'#schedule/issues?draft=w'};
const sessionChanged = () => false, couldntLoad = s => s;
let reviewFails = 0, reviewList = null, wholeFails = false;
const rotaWhole = async id => {calls.push('whole:' + id);if (wholeFails) throw new Error('Whole down');return {workspace:checked(), current_fingerprint:'fp2'};};
const readRotaReview = async () => {calls.push('review');if (reviewFails) {reviewFails--;throw new Error('Down');}
  return {o:{conflict:null, drafts:[]}, fix:reviewList ?? listFor(checked())};};
const formDialog = () => calls.push('dialog');
""" + cut(source, r'\n(async function publishDialog\(.*?\n\})\n') + r"""
const coordinator = {identity_id:'u1', roles:['coordinator']};
const out = {};
const begin = () => {
  calls.length = 0;view = 'schedule';manualPress = null;manualRequests.clear();routeParts = ['issues'];routeQuery = new URLSearchParams('draft=w');
  workspaceId = 'w';session = 1;known = 0;summaryRevisions.clear();location.hash = '#schedule/issues?draft=w';me = coordinator;
  noticeAction = null;reviewFails = 0;reviewList = null;wholeFails = false;receipt = {id:'w', revision:1};
  refresh = async () => {calls.push('refresh');};
};
const submit = () => publishDialog({workspace:stale(), current_fingerprint:'fp2'}).then(() => 'done', e => 'threw:' + e.message);
// The review read fails once: Retry is offered.
const retried = async (name, between) => {
  begin();reviewFails = 1;
  command = async kind => {calls.push(kind);return {workspace:{...receipt, validation}, validation};};
  await submit();
  const retry = noticeAction;
  between();
  const before = calls.length;
  await retry.run();await tick();
  out[name] = {offered:retry?.label ?? null, retry:calls.slice(before), after:manualRequests.size};
};
await retried('retry', () => {});
// Another check request of the draft, of the same revision, finished before Retry (a press, a direct check).
await retried('retryAfterFinished', () => {releaseManualCheck(claimCheckRequest(stale()));});
// Another one still on its way when Retry is pressed.
await retried('retryWhileHeld', () => {claimCheckRequest(stale());});
// A later revision known before the Submit's own check (or its whole read) is refused: nothing is said late.
for (const step of ['check', 'whole']) {
  begin();wholeFails = step === 'whole';
  command = async kind => {calls.push(kind);known = 2;if (step === 'check') throw new Error('Refused');
    return {workspace:{...receipt, validation}, validation};};
  out['newer:' + step] = {ended:await submit(), calls:[...calls], after:manualRequests.size};
}
// The review's Fix list names the receipt's stamp but a check of the draft is still running.
begin();reviewList = listFor(checked(), {checking:true, check_status:'running'});
command = async kind => {calls.push(kind);return {workspace:{...receipt, validation}, validation};};
out.reviewBusy = {ended:await submit(), calls:[...calls]};
begin();reviewList = listFor(checked(), {checking:true, check_status:'queued'});
out.reviewWaiting = {ended:await submit(), calls:[...calls]};
console.log(JSON.stringify(out));
""")
    check, whole, review = 'workspace.validate', 'whole:w', 'review'
    assert got['retry'] == {'offered': 'Retry', 'retry': [review, 'dialog'], 'after': 0}, got
    assert got['retryAfterFinished'] == {'offered': 'Retry', 'retry': [CHANGED], 'after': 0}, got
    assert got['retryWhileHeld'] == {'offered': 'Retry', 'retry': [CHANGED], 'after': 1}, got
    assert got['newer:check'] == {'ended': 'done', 'calls': [check, CHANGED], 'after': 0}, got
    assert got['newer:whole'] == {'ended': 'done', 'calls': [check, whole, CHANGED], 'after': 0}, got
    running = 'This rota is already being checked · press Submit when the check ends.'
    assert got['reviewBusy'] == {'ended': 'done', 'calls': [check, whole, review, 'refresh', running]}, got
    assert got['reviewWaiting'] == {'ended': 'done', 'calls': [check, whole, review, 'dialog']}, got


def test_a_direct_check_never_runs_beside_the_drafts_automatic_check_nor_speaks_after_a_reset(client_modules):
    """directCheck (readiness, a duty's requirement evidence, All checks' Check rota; v5 finding 3, v7 review) asks
    nothing while the draft's automatic check is running, joined, or asked for a later revision, while another check
    of the draft is going (checkObserved: a job the rota's list holds or this page follows), nor without coordinator
    access; a reset or a withdrawal (even regranted) while it is on its way says neither its answer (no refresh) nor
    its failure, and gives back only its own hold. All checks asks with its own reason and reads its table again.
    v8 review finding 3: a check job only the rota's held job list names (All checks' proposal read, nothing following
    it) is followed by the press (followCheckJob: its end or a failed wait reads the draft again), never left holding
    Check rota silently for good; one already followed is not followed twice."""
    from tests.test_client_app_fragments import node

    got = node(manual_check_harness(client_modules) + r"""
const out = {};
const coordinator = {identity_id:'u1', roles:['coordinator']}, withdrawn = {identity_id:'u1', roles:[]};
const adopt = account => {me = account;manualAccessRead();};
// The check job the rota's held job list names (app.ts heldCheckJob), as All checks' proposal read leaves it.
let heldJob;
const heldCheckJob = () => heldJob;
for (const mode of ['free', 'automatic', 'joined', 'laterAsked', 'observed', 'withdrawn', 'reset', 'resetFailed', 'regranted',
    'failed', 'issues', 'heldOnly', 'heldFollowed', 'heldBesideAutomatic']) {
  calls.length = 0;manualPress = null;manualRequests.clear();routeParts = ['week'];fixPanelRota = '';session = 1;
  autoChecking = false;autoCheckKey = '';checkJob = null;adopt(coordinator);heldJob = undefined;checksFollowed.clear();
  checkObserved = (id, revision) => autoCheckOwns(id, revision);
  // As app.ts checkObserved: the automatic check, the held list's job, or a job followed.
  if (mode.startsWith('held')) {heldJob = {id:'other', kind:'validation', workspace_id:'w', status:'queued'};
    checkObserved = (id, revision) => autoCheckOwns(id, revision) || !!heldJob || followingDraft(id);}
  if (mode === 'heldFollowed') checksFollowed.set('other', {id:'w', revision:1});
  if (mode === 'heldBesideAutomatic') {autoChecking = true;autoCheckKey = 'w:1:fp';}
  const gate = button();onScreen = [gate];
  if (mode === 'automatic') {autoChecking = true;autoCheckKey = 'w:1:fp';}
  if (mode === 'joined') checkJob = {id:'j', key:'w:1:fp', status:'queued', w:stale()};
  if (mode === 'laterAsked') autoCheckKey = 'w:2:fp';
  if (mode === 'observed') checkObserved = () => true;  // another tab's whole-rota check the rota's list holds
  if (mode === 'withdrawn') adopt(withdrawn);
  const answer = deferred();
  command = async (kind, payload) => {calls.push(kind + ':' + payload.reason);await answer.promise;
    if (mode.endsWith('ailed')) throw new Error('Refused');return {workspace:{...receipt, validation}, validation};};
  refresh = async () => {calls.push('refresh');};
  if (mode === 'issues') directCheck(stale(), 'Refresh issues', () => calls.push('reload'));
  else directCheck(stale());
  await tick();
  const held = [gate.disabled, manualRequests.size];
  if (mode.startsWith('reset')) {session = 2;resetManualChecks();}
  if (mode === 'regranted') {adopt(withdrawn);adopt(coordinator);}
  answer.resolve();await tick();
  out[mode] = {calls:[...calls], held, after:[gate.disabled, manualRequests.size]};
}
console.log(JSON.stringify(out));
""")
    check, free = 'workspace.validate:Routine rota check', [False, 0]
    assert got['free'] == {'calls': [check, 'refresh'], 'held': [True, 1], 'after': free}, got
    for mode in ('automatic', 'joined', 'laterAsked', 'observed', 'withdrawn'):
        assert got[mode] == {'calls': [], 'held': free, 'after': free}, (mode, got)
    for mode in ('reset', 'resetFailed', 'regranted'):
        assert got[mode] == {'calls': [check], 'held': [True, 1], 'after': free}, (mode, got)
    assert got['failed'] == {'calls': [check, 'error:Refused'], 'held': [True, 1], 'after': free}, got
    assert got['issues'] == {'calls': ['workspace.validate:Refresh issues', 'reload'], 'held': [True, 1], 'after': free}, got
    assert got['heldOnly'] == {'calls': ['follow:other'], 'held': free, 'after': free}, got
    for mode in ('heldFollowed', 'heldBesideAutomatic'):
        assert got[mode] == {'calls': [], 'held': free, 'after': free}, (mode, got)


def test_a_clash_recheck_is_one_of_the_drafts_check_requests(client_modules):
    """The recheck after a double-booked session is cancelled elsewhere (v5 finding 2) is one of the draft's check
    requests: it asks nothing while a press is on its way or the draft's automatic check runs, holds every Check again
    while it is on its way (a press then asks nothing), and its failure is said only while its request is still this
    page's (a reset meanwhile says nothing)."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    clash = cut(source, r'\n(let recheckWait = null;\nsetClashRecheck\(.*?\n\}\)\);)\n')
    got = node(manual_check_harness(client_modules) + r"""
let recheck = null, recheckTimer, pending = null;
const setClashRecheck = f => {recheck = f;};
globalThis.window = {clearTimeout() {}, setTimeout(f) {pending = f;return 1;}};
globalThis.location = {hash:'#schedule/week?edit=w'};
const sessionChanged = () => false;
const rotaMeta = async id => {calls.push('meta:' + id);return {workspace:stale(), current_fingerprint:'fp2'};};
""" + clash + r"""
const out = {};
const CLASH = 'Check again after cancelling a double-booked session';
for (const mode of ['free', 'pressOnWay', 'automatic', 'pressDuring', 'failed', 'resetFailed']) {
  calls.length = 0;manualPress = null;manualRequests.clear();routeParts = ['week'];fixPanelRota = '';session = 1;
  roles = ['coordinator'];me = {identity_id:'u1'};autoChecking = false;autoCheckKey = '';checkJob = null;
  const gate = button();onScreen = [gate];
  const press = deferred(), again = deferred();
  command = async (kind, payload) => {calls.push(kind + ':' + payload.reason);
    if (payload.reason === CLASH) {await again.promise;if (mode.endsWith('ailed')) throw new Error('Refused');}
    else await press.promise;
    return {workspace:{...receipt, validation}, validation};};
  refresh = async () => {drawn();};
  if (mode === 'automatic') {autoChecking = true;autoCheckKey = 'w:1:fp';}
  let pressed = null;
  if (mode === 'pressOnWay') {pressed = runManualCheck(stale());await tick();}
  const waited = recheck();pending();await tick();
  if (mode === 'pressDuring') {pressed = runManualCheck(stale());await tick();}
  const held = [gate.disabled, manualRequests.size];
  if (mode === 'resetFailed') {session = 2;resetManualChecks();}
  again.resolve();press.resolve();await waited;await pressed;await tick();
  out[mode] = {calls:[...calls], held, after:[gate.disabled, manualRequests.size]};
}
console.log(JSON.stringify(out));
""")
    clash, press, free = 'workspace.validate:Check again after cancelling a double-booked session', 'workspace.validate:Routine rota check', [False, 0]
    assert got['free'] == {'calls': ['meta:w', clash], 'held': [True, 1], 'after': free}, got
    assert got['pressOnWay'] == {'calls': [press, 'meta:w', CHECKED], 'held': [True, 1], 'after': free}, got
    assert got['automatic'] == {'calls': ['meta:w'], 'held': free, 'after': free}, got
    assert got['pressDuring'] == {'calls': ['meta:w', clash], 'held': [True, 1], 'after': free}, got
    assert got['failed'] == {'calls': ['meta:w', clash, 'The rota could not be checked again: Refused Use Check rota.'],
                             'held': [True, 1], 'after': free}, got
    assert got['resetFailed'] == {'calls': ['meta:w', clash], 'held': [True, 1], 'after': free}, got


def test_a_failed_worker_read_is_forgotten_and_asked_again_while_it_is_still_wanted(client_modules):
    """v5 finding 4: a failed worker summary read is never kept (no null observation, no cached rejection), and its
    asker asks again after 3 s, 10 s, then every 30 s while it still waits on it: the joined check (checkStoppable)
    gets its proof, Cancel and take-over timer once a read lands; the gate's watch (watchGateCheck) gets its bound. A
    join that ended or a watch replaced before the failure asks nothing more. No observation is concluded from a
    failure."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    parts = '\n'.join([
        cut(source, r'\n(function workerConflict\(.*?\nfunction checkSuperseded\(.*?\n\})\n'),
        cut(source, r'\n(const checkStoppable = .*?\nfunction proofLost\(.*?\n\})\n'),
        cut(source, r'\n(const workerRetryMs = .*?;\nconst readWorkers = .*?\nfunction noteSummaryRevision\(.*?\n\})\n'),
        cut(source, r'\n(const readRotaWorkers = .*?\n\};)\n'),
        cut(source, r'\n(function watchGateCheck\(.*?\n\})\n'),
    ])
    got = node(f"const {{checkCancellable, checkBoundMs, checkHolds}} = await import({json.dumps((client_modules / 'rule_check_api.js').as_uri())});" + r"""
let checkJob = null, checkDueTimer, me = {id:'u1'};
const jobWorkers = new Map(), workerReads = new Map(), workerReadAt = new Map();
const rotaWorkers = new Map(), rotaWorkerReads = new Map(), rotaWorkerTimers = new Map();
const checkOwed = new Map(), scheduleCache = {drafts:new Map()}, fixCache = new Map(), knownRevision = () => undefined;
const sayCancel = () => {}, sayCheck = () => {}, checkDue = () => {};
const serverChecking = v => v?.scope === 'command_changes', rotaFixGateCheck = () => ({kind:'waiting'});
const clearRotaWorkerTimer = id => {const t = rotaWorkerTimers.get(id);if (t) {window.clearTimeout(t.timer);rotaWorkerTimers.delete(id);}};
// What a gate is drawn in (dom.ts alive: still on the page).
const root = {isConnected:true}, alive = n => !!n && n.isConnected !== false;
// The summary read (app.ts workerEvidence): the answers the test gives, in order; 'down' fails.
const answers = [], asked = [];
const workerEvidence = w => {asked.push(w.id);const a = answers.shift();return a === 'down' ? Promise.reject(new Error('Offline')) : Promise.resolve(a);};
const workerSummary = s => s;
let nextTimer = 0;
const timers = new Map();
globalThis.window = {setTimeout(f, ms) {timers.set(++nextTimer, {f, ms});return nextTimer;}, clearTimeout(t) {timers.delete(t);}};
const tick = async () => { for (let i = 0; i < 10; i++) await new Promise(r => setImmediate(r)); };
const delays = () => [...timers.values()].map(t => Math.round(t.ms / 1000));
const fire = () => {const [k, t] = [...timers.entries()][0];timers.delete(k);t.f();};
""" + parts + r"""
const w = {id:'w', revision:1}, summary = {workspace_id:'w', revision:1, worker_liveness:'running', worker_heartbeat_max_age_seconds:30};
const now = () => new Date().toISOString();
const out = {};
// The joined queued check: two failed proofs, then one that lands.
answers.push('down', 'down', summary);
checkStoppable({id:'j', status:'queued', created_at:now()}, 'w:1:fp', w);await tick();
out.failed = {asked:asked.length, kept:workerReads.has('j'), observed:jobWorkers.has('j'), retry:delays()};
fire();await tick();out.failedAgain = {asked:asked.length, retry:delays()};
fire();await tick();out.proven = {asked:asked.length, observed:jobWorkers.get('j')?.revision ?? null, takeOver:delays()};
// The join ended before its proof failed: nothing more is asked.
timers.clear();asked.length = 0;answers.push('down');
checkStoppable({id:'k', status:'running', created_at:now()}, 'w:1:fp', w);checkJob = null;await tick();
out.ended = {asked:asked.length, retry:timers.size};
// The gate's watch of a queued check: one failed read, then one that lands.
timers.clear();asked.length = 0;answers.push('down', summary);
const data = {workspace:{id:'w', revision:1, status:'draft', validation_current:false, validation:{fingerprint:'fp1'}}};
const queued = {must:0, could:0, checking:true, check_status:'queued', check_queued_at:new Date(Date.now() - 1000).toISOString()};
watchGateCheck('w', data, queued, {kind:'waiting'}, () => {}, root);await tick();
out.gateFailed = {asked:asked.length, kept:rotaWorkerReads.has('w'), observed:rotaWorkers.has('w'), retry:delays()};
fire();await tick();out.gateProven = {asked:asked.length, bound:delays()};
// A watch replaced before its read failed asks nothing more.
timers.clear();asked.length = 0;rotaWorkers.clear();rotaWorkerReads.clear();answers.push('down');
watchGateCheck('w', data, queued, {kind:'waiting'}, () => {}, root);clearRotaWorkerTimer('w');await tick();
out.gateReplaced = {asked:asked.length, retry:timers.size};
// v7 review: a watch whose gate left the page (abandoned) is dropped at its retry: nothing more is asked, and it keeps
// no proof standing (readWorkers may forget its job again).
timers.clear();asked.length = 0;rotaWorkers.clear();rotaWorkerReads.clear();answers.push('down');
const gone = {isConnected:true};
watchGateCheck('w', data, queued, {kind:'waiting'}, () => {}, gone);await tick();
const retried = delays();gone.isConnected = false;fire();await tick();
out.gateAbandoned = {asked:asked.length, retried, retry:timers.size, watching:rotaWorkerTimers.has('w')};
console.log(JSON.stringify(out));
""")
    assert got['failed'] == {'asked': 1, 'kept': False, 'observed': False, 'retry': [3]}, got
    assert got['failedAgain'] == {'asked': 2, 'retry': [10]}, got
    assert got['proven'] == {'asked': 3, 'observed': 1, 'takeOver': [30]}, got
    assert got['ended'] == {'asked': 1, 'retry': 0}, got
    assert got['gateFailed'] == {'asked': 1, 'kept': False, 'observed': False, 'retry': [3]}, got
    assert got['gateProven'] == {'asked': 2, 'bound': [29]}, got
    assert got['gateReplaced'] == {'asked': 1, 'retry': 0}, got
    assert got['gateAbandoned'] == {'asked': 1, 'retried': [3], 'retry': 0, 'watching': False}, got


def test_a_fresh_or_failed_worker_read_never_leaves_an_older_proof_standing(client_modules):
    """v6 blocker 2: only a successful worker summary read proves a joined check's job. A fresh read clears the older
    answer at once (no Cancel, no take-over timer, checkDue sets nothing aside) and the joined check's proof follows it;
    a fresh read that fails leaves no observation and asks again (3 s), never re-arming the take-over from the older
    answer. A failure of a read replaced since never erases the later answer, and a later revision a summary named stays
    known (checkSuperseded) after its answer is cleared. The rota map starts every read with no observation and forgets
    it on failure. Controls: a proven job shows Cancel and is taken over at its bound."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    parts = '\n'.join([
        cut(source, r'\n(function workerConflict\(.*?\nfunction checkSuperseded\(.*?\n\})\n'),
        cut(source, r'\n(const checkCancelShown = .*?;)\n'),
        cut(source, r'\n(const checkStoppable = .*?\nfunction proofLost\(.*?\n\})\n'),
        cut(source, r'\n(const workerRetryMs = .*?;\nconst readWorkers = .*?\nfunction noteSummaryRevision\(.*?\n\})\n'),
        cut(source, r'\n(const readRotaWorkers = .*?\n\};)\n'),
        cut(source, r'\n(function manualAllowed\(.*?\n\})\n'),
        cut(source, r'\n(const checkDue = .*?\n\};)\n'),
    ])
    got = node(f"const {{checkCancellable, checkBoundMs, checkTakeover}} = await import({json.dumps((client_modules / 'rule_check_api.js').as_uri())});" + r"""
let checkJob = null, checkDueTimer, autoChecking = true, autoCheckKey = 'w:1:fp', me = {identity_id:'u1'}, viewing = 'w';
const CAPABILITY = {COORDINATOR:'coordinator'}, permits = k => k === 'coordinator', editableDraft = () => true;
const jobWorkers = new Map(), workerReads = new Map(), workerReadAt = new Map(), rotaWorkers = new Map(), rotaWorkerReads = new Map();
const checksEnded = new Set(), checkTaken = new Set(), checkOwed = new Map(), scheduleCache = {drafts:new Map()}, fixCache = new Map();
const knownRevision = () => undefined, checkViewDraft = () => viewing, checkStalled = () => false, checkBusy = () => false;
const sayCheck = () => {}, redraw = () => {}, workerSummary = s => s;
// The gate watches (app.ts watchGateCheck: rota → its watch and the job it times) and a draft read again
// (app.ts rereadDraft).
const rotaWorkerTimers = new Map(), rereads = [], rereadDraft = (id, revision) => rereads.push(id + ':' + revision);
const taken = [], takeOver = job => taken.push(job.id);
// Every Cancel drawn says whether it shows (app.ts sayCancel over checkCancelShown).
const cancels = [], sayCancel = () => cancels.push(checkCancelShown(autoCheckKey));
// The summary read (app.ts workerEvidence): each answer in order; 'down' fails, a deferred answers when the test says.
const answers = [];
const workerEvidence = () => {const a = answers.shift();return a === 'down' ? Promise.reject(new Error('Offline')) : a?.promise ?? Promise.resolve(a);};
const deferred = () => {let resolve, reject;const promise = new Promise((y, n) => {resolve = y;reject = n;});return {promise, resolve, reject};};
let nextTimer = 0;
const timers = new Map();
globalThis.window = {setTimeout(f, ms) {timers.set(++nextTimer, {f, ms});return nextTimer;}, clearTimeout(t) {timers.delete(t);}};
const tick = async () => { for (let i = 0; i < 10; i++) await new Promise(r => setImmediate(r)); };
const delays = () => [...timers.values()].map(t => Math.round(t.ms / 1000));
const fire = () => {const [k, t] = [...timers.entries()][0];timers.delete(k);t.f();};
""" + parts + r"""
const w = {id:'w', status:'draft', revision:1}, key = autoCheckKey;
// A bound of 0 s: a proven queued job is due at once, so a take-over shows whether the proof stands.
const summary = (revision = 1) => ({workspace_id:'w', revision, worker_liveness:'running', worker_heartbeat_max_age_seconds:0});
const state = () => {const due = (checkDue('j'), taken.splice(0));
  return {observed:jobWorkers.has('j') ? jobWorkers.get('j')?.revision ?? null : 'none', cancel:checkCancelShown(key), timers:delays(), due};};
const out = {};
// Control: the joined queued job, proven this revision's own.
answers.push(summary());
checkStoppable({id:'j', status:'queued', created_at:new Date().toISOString()}, key, w);await tick();
out.proven = state();
// A fresh read (a press proving the job again): the older answer no longer stands while it is out.
let fresh = deferred();answers.push(fresh);cancels.length = 0;
const asked = readWorkers('j', w, () => {}, true);
out.during = {...state(), cancels:[...cancels]};
fresh.resolve(summary());await asked;await tick();
out.reproven = state();
// A fresh read that fails: no observation, no take-over from the older answer, and the proof is asked again.
answers.push('down');cancels.length = 0;
await readWorkers('j', w, () => {}, true).catch(() => {});await tick();
out.failed = {...state(), cancels:[...cancels]};
answers.push(summary());fire();await tick();
out.retried = state();
// A failure of a read replaced since never erases the later answer (job 'k', not joined: no retry either).
const older = deferred(), newer = deferred();answers.push(older, newer);
readWorkers('k', w, () => {});readWorkers('k', w, () => {}, true);
newer.resolve(summary());await tick();older.reject(new Error('Offline'));await tick();
out.staleFailure = {observed:jobWorkers.get('k')?.revision ?? null, current:workerReads.has('k'), timers:delays()};
// A later revision a summary named stays known once a fresh read clears that answer, and after that read fails.
const later = deferred();answers.push(summary(2), later);
await readWorkers('m', w, () => {});const was = checkSuperseded('w', 1);
readWorkers('m', w, () => {}, true);const cleared = [jobWorkers.get('m'), checkSuperseded('w', 1)];
later.reject(new Error('Offline'));await tick();
out.superseded = {was, cleared, failed:[jobWorkers.has('m'), checkSuperseded('w', 1)]};
// The rota map: an older answer never stands while a read is out, and a failed read leaves none.
summaryRevisions.clear();rotaWorkers.set('w', summary());
const rota = deferred();answers.push(rota);let failedRota = 0;
readRotaWorkers('w', w, () => {}, () => failedRota++);
const rotaDuring = rotaWorkers.get('w');
rota.reject(new Error('Offline'));await tick();
out.rota = {during:rotaDuring, failed:[rotaWorkers.has('w'), rotaWorkerReads.has('w'), failedRota]};
// A rota read dropped meanwhile (a press forgets the rota's reads) never erases the next read's answer.
const first = deferred(), second = deferred();answers.push(first, second);
readRotaWorkers('w', w, () => {}, () => {});rotaWorkers.delete('w');rotaWorkerReads.delete('w');
readRotaWorkers('w', w, () => {}, () => {});second.resolve(summary());await tick();first.reject(new Error('Offline'));await tick();
out.rotaStale = rotaWorkers.get('w')?.revision ?? null;
// v7 review: the bound of eight never forgets a proof someone waits on (the joined check's, or the job a gate's watch
// times): nine other jobs read later forget only reads nobody waits on, oldest first.
summaryRevisions.clear();checkJob = null;workerReads.clear();jobWorkers.clear();workerReadAt.clear();timers.clear();
answers.push(summary());checkStoppable({id:'j', status:'queued', created_at:new Date().toISOString()}, key, w);await tick();
rotaWorkerTimers.set('x', {job:'o0'});
for (let i = 0; i < 9; i++) {answers.push(summary());await readWorkers('o' + i, w, () => {});}
out.evicted = {joined:[workerReads.has('j'), jobWorkers.get('j')?.revision ?? null], watched:workerReads.has('o0'),
  forgotten:[workerReads.has('o1'), workerReads.has('o2')], size:workerReads.size};
rotaWorkerTimers.clear();
// A summary naming a later revision than the draft held reads it again, once per revision named (no spinner or
// refused Check again is left on the older revision).
summaryRevisions.clear();scheduleCache.drafts.set('w', {workspace:{id:'w', revision:1}});
answers.push(summary(2), summary(2));await readWorkers('n1', w, () => {});await readWorkers('n2', w, () => {});
out.reread = [...rereads];scheduleCache.drafts.clear();
console.log(JSON.stringify(out));
""")
    assert got['proven'] == {'observed': 1, 'cancel': True, 'timers': [0], 'due': ['j']}, got
    assert got['during'] == {'observed': None, 'cancel': False, 'timers': [], 'due': [], 'cancels': [False]}, got
    assert got['reproven'] == {'observed': 1, 'cancel': True, 'timers': [0], 'due': ['j']}, got
    assert got['failed'] == {'observed': 'none', 'cancel': False, 'timers': [3], 'due': [], 'cancels': [False, False]}, got
    assert got['retried'] == {'observed': 1, 'cancel': True, 'timers': [0], 'due': ['j']}, got
    assert got['staleFailure'] == {'observed': 1, 'current': True, 'timers': [0]}, got
    assert got['superseded'] == {'was': True, 'cleared': [None, True], 'failed': [False, True]}, got
    assert got['rota'] == {'during': None, 'failed': [False, False, 1]}, got
    assert got['rotaStale'] == 1, got
    assert got['evicted'] == {'joined': [True, 1], 'watched': True, 'forgotten': [False, False], 'size': 8}, got
    assert got['reread'] == ['w:1'], got


def test_a_withdrawn_access_owes_no_retry_and_a_regrant_never_revives_one(client_modules):
    """v5 finding 5: a stopped check's Check again drawn before the coordinator access was withdrawn owes nothing; a
    retry owed before a withdrawal is dropped with it, so the regrant's draw asks for no check; with access kept, the
    page drawn next takes it once."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    parts = '\n'.join([
        cut(source, r'\n(const checkAgain = .*?\n\};)\n'),
        cut(source, r'\n(function followCheck\(id, data\) \{.*?\n\})\n'),
        cut(source, r'\n(const jobsOf = .*?;\nconst confirmedJobs = .*?;\nconst heldCheckJob = .*?;)\n'),
    ])
    got = node(manual_check_harness(client_modules) + r"""
let lastJobs = null, checkGone = '';
const autoCheck = () => calls.push('auto'), clearSettledCheck = () => {}, ownSavingNow = () => false;
""" + parts + r"""
const coordinator = {identity_id:'u1', roles:['coordinator']}, withdrawn = {identity_id:'u1', roles:[]};
const adopt = account => {me = account;manualAccessRead();};
routeParts = ['issues'];routeQuery = new URLSearchParams('draft=w');workspaceId = 'w';
const data = {workspace:stale(3), current_fingerprint:'fp2'};
const stop = () => ({rota:'w', revision:3, lead:'The check stopped', cause:'', refused:false});
const asked = () => calls.filter(c => String(c).startsWith('workspace.validate')).length;
const out = {};
adopt(coordinator);
let drawnStop = stop();checkStop = drawnStop;adopt(withdrawn);
out.withdrawn = [checkAgain(drawnStop, data.workspace), checkOwed.has('w')];
adopt(coordinator);drawnStop = stop();checkStop = drawnStop;
out.owed = [checkAgain(drawnStop, data.workspace), checkOwed.get('w')?.retry ?? null];
adopt(withdrawn);adopt(coordinator);
followCheck('w', data);await tick();
out.regranted = [checkOwed.has('w'), asked()];
drawnStop = stop();checkStop = drawnStop;checkAgain(drawnStop, data.workspace);
followCheck('w', data);await tick();followCheck('w', data);await tick();
out.kept = asked();
console.log(JSON.stringify(out));
""")
    assert got == {'withdrawn': [False, False], 'owed': [True, True], 'regranted': [False, 0], 'kept': 1}, got


def test_every_check_request_moves_the_drafts_generation_and_a_stale_give_back_does_not(client_modules):
    """v7 review: the draft's check generation (checkGeneration) moves when a check request of the draft is claimed and
    when it is given back, so a step that read before a request asked and finished in between knows it; a request
    given back again, or dropped before (a reset), moves nothing more. The session, a withdrawn access and the visit
    move it too; another draft's request leaves it as it was."""
    from tests.test_client_app_fragments import node

    got = node(manual_check_harness(client_modules) + r"""
const g = () => checkGeneration('w'), out = {};
let before = g();
const a = claimCheckRequest(stale());out.claimed = g() !== before;
before = g();releaseManualCheck(a);out.released = g() !== before;
before = g();releaseManualCheck(a);out.again = g() !== before;
before = g();claimCheckRequest({...stale(), id:'x'});out.otherDraft = g() !== before;manualRequests.clear();
const b = claimCheckRequest(stale());session = 2;resetManualChecks();
before = g();releaseManualCheck(b);out.droppedRelease = g() !== before;
session = 1;before = g();session = 2;out.session = g() !== before;session = 1;
before = g();checkAccessEpoch++;out.epoch = g() !== before;
before = g();checkVisit++;out.visit = g() !== before;
console.log(JSON.stringify(out));
""")
    assert got == {'claimed': True, 'released': True, 'again': False, 'otherDraft': False, 'droppedRelease': False,
                   'session': True, 'epoch': True, 'visit': True}, got


def test_worker_evidence_falls_back_to_full_summary_on_rolling_deploy_422(client_modules):
    """An older rolling-deploy server rejects view=worker, so retry the same evidence from the full summary without
    surfacing a read error to the planner."""
    from tests.test_client_app_fragments import cut, node

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    worker_evidence = cut(source, r'\n(function workerEvidence\(w\) \{.*?\n\})\n')
    got = node(r"""
class ApiError extends Error {constructor(code, message, status) {super(message);this.code=code;this.status=status;}}
const calls = [], summary = {workspace_id:'w', revision:3, worker_liveness:'running', worker_heartbeat_max_age_seconds:30};
const responses = [new ApiError('SCHEMA_INVALID', 'Review the form values.', 422), summary];
const freshBackground = async path => {calls.push(path);const answer = responses.shift();if (answer instanceof Error) throw answer;return answer;};
""" + worker_evidence + r"""
const value = await workerEvidence({id:'w'});
console.log(JSON.stringify({calls, value}));
""")
    assert got == {
        'calls': ['/api/workspaces/w/summary?view=worker', '/api/workspaces/w/summary'],
        'value': {'workspace_id': 'w', 'revision': 3, 'worker_liveness': 'running',
                  'worker_heartbeat_max_age_seconds': 30},
    }
