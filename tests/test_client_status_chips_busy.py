"""Unit tests for schedule status chips and check-busy state (`fixPills`, `fixListPage`,
`runManualCheck`, `rotaHealth` summary normalisation, and `autoschedule_live` disposal)
executed from the real compiled TypeScript modules in Node."""
import json
import subprocess

from tests.test_client_app_fragments import cut, node
from tests.test_client_fix_gate_check import GATE_DOM


def run_node(client_modules, body):
    script = (
        GATE_DOM
        + f"const f = await import({json.dumps((client_modules / 'fix_list.js').as_uri())});"
        + f"const r = await import({json.dumps((client_modules / 'rule_check_api.js').as_uri())});"
        + "const out = {};"
        + body
        + "console.log(JSON.stringify(out));process.exit(0);"
    )
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_fix_pills_set_aria_busy_only_while_a_check_is_actively_running(client_modules):
    out = run_node(client_modules, r"""
const base = {
  must: 0, could: 2, score: 82.5, uncapped_score: 82.5,
  places_filled: 6, places_total: 6, places_open: 0,
  checks_must: 0, checks_could: 2, fairness_checks: 0, acknowledged: 0,
  submit_blocked: false, checked_at: '2026-10-04T09:00:00Z',
};
const inspectPills = wrap => wrap.querySelectorAll('.health-pill').map(p => ({
  label: p.attrs['aria-label'] ?? null,
  busy: p.attrs['aria-busy'] ?? null,
  spinner: p.querySelectorAll('.spinner').length,
}));

out.idle = inspectPills(f.fixPills({...base, checking: false}, {step: 'submit'}));
out.activeRunning = inspectPills(f.fixPills({...base, checking: true, check_status: 'running'}, {step: 'submit'}));
out.activeQueued = inspectPills(f.fixPills({...base, checking: true, check_status: 'queued'}, {step: 'submit'}));
out.activeUnlabelled = inspectPills(f.fixPills({...base, checking: true}, {step: 'submit'}));
out.staleWithFlag = inspectPills(f.fixPills({...base, checking: true, stale: true}, {step: 'submit'}));
out.succeededWithFlag = inspectPills(f.fixPills({...base, checking: true, check_status: 'succeeded'}, {step: 'submit'}));
out.failedWithFlag = inspectPills(f.fixPills({...base, checking: true, check_status: 'failed'}, {step: 'submit'}));
out.cancelledWithFlag = inspectPills(f.fixPills({...base, checking: true, check_status: 'cancelled'}, {step: 'submit'}));
out.stoppedWithFlag = inspectPills(f.fixPills({
  ...base, checking: true, check_stop: {lead: 'The check stopped.', cause: ''},
}, {step: 'submit'}));
""")
    for pill in out['idle']:
        assert pill['busy'] is None and pill['spinner'] == 0, out['idle']
    assert out['idle'][0]['label'] == 'Ready to submit · score 82.5'
    assert out['idle'][1]['label'] == '2 could improve'

    for key in ('activeRunning', 'activeQueued', 'activeUnlabelled'):
        assert len(out[key]) == 2
        for pill in out[key]:
            assert pill['busy'] == 'true' and pill['spinner'] == 1, (key, out[key])

    for key in ('staleWithFlag', 'succeededWithFlag', 'failedWithFlag', 'cancelledWithFlag', 'stoppedWithFlag'):
        assert len(out[key]) == 2
        for pill in out[key]:
            assert pill['busy'] is None and pill['spinner'] == 0, (key, out[key])


def test_fix_list_page_clears_body_aria_busy_when_gate_is_not_waiting_or_running(client_modules):
    out = run_node(client_modules, r"""
Object.defineProperty(N.prototype, 'placeholder', {
  get() { return this.attrs.placeholder || ''; },
  set(v) { this.attrs.placeholder = String(v); },
});
N.prototype.focus = () => {};
globalThis.MutationObserver = class { observe() {} disconnect() {} };
globalThis.fetch = async url => ({
  ok: true, status: 200,
  headers: new Headers({'content-type': 'application/json'}),
  text: async () => JSON.stringify({views: []}),
});
const makeList = summary => ({
  workspace_id: 'w1', revision: 1, fingerprint: 'fp1',
  summary: {
    must: 0, could: 1, score: 88, uncapped_score: 88,
    places_filled: 4, places_total: 4, places_open: 0,
    checks_must: 0, checks_could: 1, fairness_checks: 0, acknowledged: 0,
    submit_blocked: false, checked_at: '2026-10-04T09:00:00Z', ...summary,
  },
  causes: [],
});
const renderBusy = async (summary, check) => {
  const host = document.createElement('div');
  document.body.appendChild(host);
  await f.fixListPage(host, 'w1', {
    step: 'submit',
    read: async () => makeList(summary),
    checks: () => {},
    check,
  });
  return host.querySelector('.fix-body')?.attrs?.['aria-busy'] ?? null;
};

out.running = await renderBusy({checking: true, check_status: 'running'}, {kind: 'running', words: 'Checking the rota'});
out.waiting = await renderBusy({checking: true, check_status: 'queued'}, {kind: 'waiting', words: 'Waiting to check'});
out.unstarted = await renderBusy({checking: true, check_status: 'queued'}, {kind: 'unstarted', words: r.CHECK_NOT_STARTED});
out.stopped = await renderBusy({checking: true, check_status: 'failed'}, {kind: 'stopped', words: 'Check stopped'});
out.stale = await renderBusy({checking: true, stale: true}, {kind: 'stale', words: 'Needs a check'});
out.idle = await renderBusy({checking: true, check_status: 'succeeded'}, {kind: 'idle', words: ''});
""")
    assert out == {
        'running': 'true',
        'waiting': 'true',
        'unstarted': None,
        'stopped': None,
        'stale': None,
        'idle': None,
    }


def test_run_manual_check_clears_aria_busy_even_when_refresh_leaves_buttons_mounted(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    fn = cut(source, r'\n(async function runManualCheck\([^\n]*\{.*?\n\})\n')
    got = node(r"""
const mkBtn = (cls, text) => {
  const label = {textContent: text};
  const attrs = {};
  return {
    disabled: false,
    classList: {contains: c => cls.split(' ').includes(c)},
    lastElementChild: label,
    attrs,
    setAttribute(k, v) { attrs[k] = String(v); },
    removeAttribute(k) { delete attrs[k]; },
  };
};
const pill = mkBtn('health-pill warn', 'Needs a check');
const gateBtn = mkBtn('button fix-check-again', 'Check again');
let manualCheckRota = '', autoCheckKey = '', checkCancelled = '', checkStop = null, checkUnstarted = '', autoChecking = false, checkJob = null;
const scheduleCache = {drafts: new Map()}, checkOwed = new Map([['w1', {revision: 3}]]);
const fixCache = new Map(), rotaWorkers = new Map(), rotaWorkerReads = new Map();
const clearRotaWorkerTimer = () => {}, forgetWholeRead = () => {};
const alive = () => true, checkStalled = () => false, stopJob = async () => {};
const TERMS = {needsCheck: 'Needs a check'}, plannerRota = null;
const notify = () => {}, reportError = () => {};
globalThis.document = {querySelectorAll: () => [gateBtn]};
const command = async () => ({validation: {error_count: 0, warning_count: 1}});
const refresh = async () => {};
""" + fn + r"""
await runManualCheck({id: 'w1', revision: 3}, pill);
console.log(JSON.stringify({
  manualCheckRota,
  owed: checkOwed.has('w1'),
  pillDisabled: pill.disabled,
  pillBusy: pill.attrs['aria-busy'] ?? null,
  pillText: pill.lastElementChild.textContent,
  gateDisabled: gateBtn.disabled,
  gateBusy: gateBtn.attrs['aria-busy'] ?? null,
}));
""")
    assert got == {
        'manualCheckRota': '',
        'owed': False,
        'pillDisabled': False,
        'pillBusy': None,
        'pillText': 'Needs a check',
        'gateDisabled': False,
        'gateBusy': None,
    }


def test_autoschedule_live_clears_grid_aria_busy_on_failed_or_cancelled_finish(client_modules):
    script = (
        GATE_DOM
        + r"""
globalThis.performance = {now: () => 1000};
globalThis.requestAnimationFrame = () => 1;
globalThis.cancelAnimationFrame = () => {};
globalThis.setInterval = () => 1;
globalThis.clearInterval = () => {};
globalThis.window = Object.assign(new EventTarget(), {
  setTimeout, clearTimeout, setInterval, clearInterval,
  matchMedia: () => ({matches: false, addEventListener() {}}),
  innerWidth: 1440, innerHeight: 900, scrollY: 0,
});
"""
        + f"const m = await import({json.dumps((client_modules / 'autoschedule_live.js').as_uri())});"
        + r"""
const host = document.createElement('div');
host.id = 'schedule-view';
host.dataset.viewKey = 'w1|v|people|edit';
const grid = document.createElement('div');
grid.className = 'people-grid';
host.appendChild(grid);
document.body.appendChild(host);
document.getElementById = id => id === 'schedule-view' ? host : null;
const hooks = {
  data: {workspace: {id: 'w1'}, shifts: []},
  settings: () => ({mode: 'live', speed: 1, max_updates_per_second: 10, step_change: 'fade'}),
  day: () => '2026-10-04',
  duty: () => ({code: 'D', hue: 'teal', name: 'Day', time: '08:00'}),
  name: () => 'Clinician',
  label: () => 'Clinician',
  read: async () => ({}),
  redraw: () => {},
};
const run = m.liveRun('job-1', hooks, true);
run.update({id: 'job-1', status: 'running', progress: {stage: 'searching'}}, null);
run.tick();
const busyDuringRun = grid.attrs['aria-busy'] ?? null;
run.finish({id: 'job-1', status: 'failed', result: null}, null);
const busyAfterFail = grid.attrs['aria-busy'] ?? null;
console.log(JSON.stringify({busyDuringRun, busyAfterFail}));
process.exit(0);
"""
    )
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    got = json.loads(done.stdout.strip().splitlines()[-1])
    assert got == {'busyDuringRun': 'true', 'busyAfterFail': 'false'}


def test_schedule_rota_health_clears_stale_checking_flag_when_idle_stale_or_stalled(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    snippet = cut(
        source,
        r'\n(\s*const activeSummary = .*?\n\s*const idleSummary = .*?\n\s*const withWords = .*?\n\s*rotaHealth = .*?TERMS\.needsCheck\);)\n',
    )
    got = node(r"""
const seen = {};
const fixSum = {
  must: 0, could: 2, score: 84, uncapped_score: 84,
  checking: true, stale: true, check_status: 'failed',
};
const el = (tag, attrs = {}, ...kids) => ({tag, attrs, kids, append(...xs) { this.kids.push(...xs); }});
const icon = name => ({icon: name});
const TERMS = {notChecked: 'Not checked', checked: 'Checked', needsCheck: 'Needs a check'};
const WHOLE_LOADING = 'Loading the whole rota…';
const validate = el('button', {class: 'health-pill warn'}, 'Needs a check');
const longCheck = () => el('span', {}, 'Checking');
const checkingWords = s => s === 'running' ? 'Checking the rota' : 'Waiting to check';
const waitingWord = () => 'Waiting to check';
const footerIsPublished = () => false;
const staleHealth = (pills, check) => ({staleWrapped: true, pills, check});
const w = {archived_at: null};
const outdated = false, reading = false;
let wholeBusy = null, rotaHealth = null;
const checkJob = {status: 'running'}, checkSync = false, provisional = {status: 'running'};
for (const kind of ['counts', 'stale', 'stalled', 'checking', 'provisional', 'waiting']) {
  const passed = [];
  const health = s => { passed.push(s); return el('div', {class: 'fix-pills'}); };
""" + snippet + r"""
  seen[kind] = passed.map(s => ({checking: s.checking, stale: !!s.stale, check_status: s.check_status ?? null}));
}
console.log(JSON.stringify(seen));
""")
    assert got == {
        'counts': [{'checking': False, 'stale': False, 'check_status': 'failed'}],
        'stale': [{'checking': False, 'stale': True, 'check_status': 'failed'}],
        'stalled': [{'checking': False, 'stale': True, 'check_status': 'failed'}],
        'checking': [{'checking': True, 'stale': False, 'check_status': 'running'}],
        'provisional': [{'checking': True, 'stale': False, 'check_status': 'running'}],
        'waiting': [{'checking': True, 'stale': False, 'check_status': 'queued'}],
    }

