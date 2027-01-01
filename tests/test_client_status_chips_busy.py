"""Unit tests for schedule status chips and check-busy state (`fixPills`, `fixListPage`,
`runManualCheck`, `rotaHealth` summary normalisation, and `autoschedule_live` disposal)
executed from the real compiled TypeScript modules in Node."""
import json
import subprocess

from tests.test_client_app_fragments import cut, node
from tests.test_client_fix_gate_check import GATE_DOM, manual_check_harness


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

    # Not "Ready", no score and no green beside a check that runs or has not answered: only what could improve stays.
    for key in set(out) - {'idle'}:
        assert [pill['label'] for pill in out[key]] == ['2 could improve'], (key, out[key])
    for key in ('activeRunning', 'activeQueued', 'activeUnlabelled'):
        for pill in out[key]:
            assert pill['busy'] == 'true' and pill['spinner'] == 1, (key, out[key])

    for key in ('staleWithFlag', 'succeededWithFlag', 'failedWithFlag', 'cancelledWithFlag', 'stoppedWithFlag'):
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
    out = node(manual_check_harness(client_modules) + r"""
const pill = button('health-pill warn', 'Needs a check');
const gateBtn = button('button fix-check-again', 'Check again');
onScreen = [gateBtn];
checkOwed.set('w', {revision: 1});
command = async () => ({validation: {error_count: 0, warning_count: 1}});
await runManualCheck(stale(), pill);
// The press is cleared too (asserted beside the landed state, which stays as it was).
console.log(JSON.stringify({pressCleared: manualPress === null, got: {
  manualCheckRota: manualRequests.keys().next().value ?? '',
  owed: checkOwed.has('w'),
  pillDisabled: pill.disabled,
  pillBusy: pill.attrs['aria-busy'] ?? null,
  pillText: pill.lastElementChild.textContent,
  gateDisabled: gateBtn.disabled,
  gateBusy: gateBtn.attrs['aria-busy'] ?? null,
}}));
""")
    assert out['pressCleared'] is True, out
    got = out['got']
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
        r'\n(\s*const activeSummary = .*?\n\s*const idleSummary = .*?\n\s*const withWords = .*?\n\s*rotaHealth = .*?: needsCheck\(\);)\n',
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
// Year reads no sessions: `holds` is its compact read's answer (checkHolds).
for (const name of ['counts', 'counts out of date', 'counts out of date reader', 'stale', 'stalled', 'checking', 'provisional', 'waiting']) {
  const passed = [], kind = name.split(' ')[0], holds = name === 'counts';
  const draft = !name.endsWith('reader');  // someone who may check this draft
  const health = s => { passed.push(s); return el('div', {class: 'fix-pills'}); };
""" + snippet + r"""
  seen[name] = passed.map(s => ({checking: s.checking, stale: !!s.stale, check_status: s.check_status ?? null}));
  if (name.startsWith('counts out of date')) seen[name].push(rotaHealth.check === validate ? 'a button' : rotaHealth.check.tag);
}
console.log(JSON.stringify(seen));
""")
    assert got == {
        'counts': [{'checking': False, 'stale': False, 'check_status': 'failed'}],
        # Who may check the draft gets "Needs a check" to press; a reader gets it as words.
        'counts out of date': [{'checking': False, 'stale': True, 'check_status': 'failed'}, 'a button'],
        'counts out of date reader': [{'checking': False, 'stale': True, 'check_status': 'failed'}, 'span'],
        'stale': [{'checking': False, 'stale': True, 'check_status': 'failed'}],
        'stalled': [{'checking': False, 'stale': True, 'check_status': 'failed'}],
        'checking': [{'checking': True, 'stale': False, 'check_status': 'running'}],
        'provisional': [{'checking': True, 'stale': False, 'check_status': 'running'}],
        'waiting': [{'checking': True, 'stale': False, 'check_status': 'queued'}],
    }



def test_footer_zero_findings_distinguish_completed_missed_and_superseded_checks(client_modules):
    out = run_node(client_modules, r"""
const queued = '2026-10-04T09:00:00.000001Z';
const summary = {must:0, could:0, score:0, checking:false, check_status:'not_started', check_queued_at:queued};
for(const [key, patch] of Object.entries({
  absent:{check_status:null,checked_at:null}, missed:{checked_at:null}, failed:{check_status:'failed',checked_at:queued},
  done:{check_status:'succeeded',checked_at:queued},
  newer:{checked_at:'2026-10-04T09:00:00.000002+00:00'},
})){
  const s = {...summary,...patch};
  out[key] = [r.summaryGateCheck(s,{current:true}).kind, f.fixPills(s,{step:'submit'}).textContent];
}
""")
    assert out == {'absent': ['stale', ''], 'missed': ['unstarted', ''], 'failed': ['stopped', ''],
                   'done': ['idle', 'Ready · score 0'], 'newer': ['idle', 'Ready · score 0']}
