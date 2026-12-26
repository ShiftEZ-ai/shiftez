"""Client unit & CSS contract tests for save-state frame alignment (issue 1853):
1. Stopped check gate warning icon token + warning small button class (with light/dark WCAG contrast).
2. Affected cells hide earlier issue markers while checking (replaced by the neutral clock) and restore settled markers.
3. One continuous elapsed clock across save start and server `stale_since` that resets cleanly when settled.
"""
import json
from pathlib import Path
import re
import subprocess

from tests.test_client_fix_gate_check import GATE_DOM
from tests.test_web_css_tokens import _contrast, block

ROOT = Path(__file__).resolve().parents[1]
CSS = (ROOT / 'apps/web/public/assets/app.css').read_text(encoding='utf-8')
APP_TS = (ROOT / 'apps/web/src/app.ts').read_text(encoding='utf-8')

WEEK_DOM = GATE_DOM + r"""
for (const k of ['HTMLInputElement', 'HTMLAnchorElement', 'HTMLDivElement', 'HTMLTableElement']) {
  if (!globalThis[k]) globalThis[k] = class extends N {};
}
N.prototype.focus = function () {};
N.prototype.scrollIntoView = function () {};
N.prototype.getBoundingClientRect = () => ({left: 0, top: 0, right: 200, bottom: 40, width: 200, height: 40});
if (!document.createDocumentFragment) {
  document.createDocumentFragment = () => new N('#fragment');
}
globalThis.requestAnimationFrame = cb => { cb(0); return 0; };
globalThis.cancelAnimationFrame = () => {};
globalThis.matchMedia = window.matchMedia;
globalThis.location = {hash: ''};
"""


def _run_node(client_modules, imports, body):
    import_lines = ''.join(
        f"const {alias} = await import({json.dumps((client_modules / filename).as_uri())});"
        for alias, filename in imports.items()
    )
    script = WEEK_DOM + import_lines + "const out = {};" + body + "console.log(JSON.stringify(out));process.exit(0);"
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def _theme_palettes():
    blocks = {
        'light': block(':root,.export-sheet'),
        'dark': block(':root[data-theme=dark]'),
        'system dark': block('@media (prefers-color-scheme:dark){:root:not([data-theme=light])'),
    }
    return {name: dict(re.findall(r'(--[\w-]+):(#[0-9A-Fa-f]{6})\b', text)) for name, text in blocks.items()}


def test_stopped_check_gate_warning_icon_and_button_tokens_meet_contrast():
    """Item 1 CSS: `.fix-gate.warn>.icon` has a single warning-token rule and `.button.warn` meets AA contrast in
    light, explicit dark and system dark themes."""
    icon_rules = re.findall(r'\.fix-gate\.warn>\.icon\{([^}]*)\}', CSS)
    assert len(icon_rules) == 1, f'expected exactly one .fix-gate.warn>.icon rule, got {icon_rules}'
    icon_token = re.search(r'color:var\((--[\w-]+)\)', icon_rules[0]).group(1)
    assert icon_token in {'--warn', '--warn-text'}, icon_token

    btn_rules = re.findall(r'\.button\.warn\{([^}]*)\}', CSS)
    assert len(btn_rules) == 1, btn_rules
    btn_border = re.search(r'border-color:var\((--[\w-]+)\)', btn_rules[0]).group(1)
    btn_text = re.search(r'color:var\((--[\w-]+)\)', btn_rules[0]).group(1)

    low = {}
    for theme, pal in _theme_palettes().items():
        if _contrast(pal[icon_token], pal['--warn-soft']) < 4.5:
            low[f'{theme} icon {icon_token} on --warn-soft'] = round(_contrast(pal[icon_token], pal['--warn-soft']), 2)
        for bg in ('--surface', '--hover'):
            if _contrast(pal[btn_text], pal[bg]) < 4.5:
                low[f'{theme} button {btn_text} on {bg}'] = round(_contrast(pal[btn_text], pal[bg]), 2)
        for bg in ('--surface', '--warn-soft'):
            if _contrast(pal[btn_border], pal[bg]) < 3.0:
                low[f'{theme} border {btn_border} on {bg}'] = round(_contrast(pal[btn_border], pal[bg]), 2)
    assert not low, low


def test_stopped_check_gate_renders_warning_small_check_again_button(client_modules):
    """Item 1 DOM: stopped and warning Fix gates render `Check again` with the warning small button class."""
    out = _run_node(
        client_modules,
        {'f': 'fix_list.js', 'r': 'rule_check_api.js'},
        r"""
const base = {
  must: 1, could: 0, places_filled: 1, places_total: 2, places_open: 1,
  checks_must: 1, checks_could: 0, fairness_checks: 0, acknowledged: 0,
  submit_blocked: true, checked_at: '2026-10-04T09:00:00Z',
};
const stoppedGate = f.fixGate({...base, check_stop: {lead: 'The check stopped.', cause: '', tryAgain: () => {}}});
const stoppedBtn = stoppedGate.querySelector('button');
out.stoppedGateClass = stoppedGate.className;
out.stoppedIcon = stoppedGate.querySelector('.icon')?.attrs?.['data-icon'] ?? null;
out.stoppedBtnText = stoppedBtn?.textContent ?? null;
out.stoppedBtnClasses = stoppedBtn ? stoppedBtn.className.split(/\s+/).filter(Boolean) : [];

const warnGate = f.fixGate(base, undefined, undefined, 'submit', {
  kind: 'stopped', words: 'Check stopped', checkAgain: () => {},
});
const warnBtn = warnGate.querySelector('.fix-check-again');
out.warnBtnText = warnBtn?.textContent ?? null;
out.warnBtnClasses = warnBtn ? warnBtn.className.split(/\s+/).filter(Boolean) : [];
""",
    )
    assert 'fix-gate' in out['stoppedGateClass'] and 'warn' in out['stoppedGateClass']
    assert out['stoppedIcon'] == 'clock'
    assert out['stoppedBtnText'] == 'Check again'
    assert {'button', 'secondary', 'small', 'warn'} <= set(out['stoppedBtnClasses']), out['stoppedBtnClasses']
    assert out['warnBtnText'] == 'Check again'
    assert {'button', 'secondary', 'small', 'warn', 'fix-check-again'} <= set(out['warnBtnClasses']), out['warnBtnClasses']


def test_affected_cell_replaces_stale_markers_with_clock_until_settled(client_modules):
    """Item 2: while a shift is in `stale_shift_ids` and checking is active, its cell hides earlier issue markers and
    shows only the neutral clock; unaffected cells keep their markers, a check that stopped shows them again beside the
    clock, and settled cells restore the settled markers."""
    assert '--wk-pending-clear' not in CSS and '.iss-mark + .wk-pending' not in CSS

    out = _run_node(
        client_modules,
        {'pw': 'planner_week.js', 'pr': 'planner_logic.js'},
        r"""
const shift = (id, day, personId) => ({
  id,
  start: day + 'T08:00:00Z',
  end: day + 'T12:00:00Z',
  cancelled: false,
  locked: false,
  type_snapshot: {id: 't1', name: 'Clinic', code: 'CL', colour: 'teal'},
  location_id: 'loc1',
  service_ids: ['srv1'],
  participants: personId ? [{id: 'a-' + id, person_id: personId, participation: 'independent'}] : [],
});
const makeData = (validation) => ({
  workspace: {
    id: 'w1',
    name: 'Draft rota',
    status: 'draft',
    revision: 3,
    starts_on: '2026-10-04',
    ends_on: '2026-10-10',
    validation,
  },
  shifts: [
    shift('s1', '2026-10-04', 'p1'),
    shift('s2', '2026-10-05', 'p2'),
  ],
  coverage: [
    {shift_id: 's1', required: 2, available: 1, gap: 1, open: 1, basic: 1},
    {shift_id: 's2', required: 1, available: 1, gap: 0, open: 0, basic: 0},
  ],
  leave: [],
  wishes: [],
});
const ctx = {
  me: {
    identity_id: 'id1',
    person_id: 'p0',
    organisation: {timezone: 'UTC', week_start: 6},
    department: {name: 'Clinical department'},
  },
  catalogues: {
    people: [
      {id: 'p1', display_name: 'Clinician A', short_code: 'CA'},
      {id: 'p2', display_name: 'Clinician B', short_code: 'CB'},
    ],
    services: [{id: 'srv1', name: 'Outpatients'}],
    locations: [{id: 'loc1', name: 'Room 1'}],
    categories: [],
    memberships: [],
    assignment_types: [{id: 't1', name: 'Clinic', code: 'CL', colour: 'teal'}],
  },
  navigate() {},
};
const period = {unit: 'week', start: '2026-10-04', end: '2026-10-10', days: ['2026-10-04', '2026-10-05']};
const findings = [
  {shift_id: 's1', person_id: null, severity: 'error', code: 'COVERAGE_MINIMUM', message: 'Needs 1 more person'},
  {shift_id: 's1', person_id: null, severity: 'error', code: 'SKILL_GAP', message: 'Missing required skill'},
  {shift_id: 's1', person_id: 'p1', severity: 'error', code: 'REST_SHORT', message: 'Rest gap too short'},
  {shift_id: 's2', person_id: 'p2', severity: 'error', code: 'REST_SHORT', message: 'Rest gap too short'},
];
const inspectCells = (validation, checkEnded) => {
  pr.setCheckEnded(() => checkEnded);
  const data = makeData(validation);
  const grid = pw.weekGrid(ctx, data, data.shifts, period, () => {}, {
    editable: true,
    selected: new Set(),
    name: p => p ? p.display_name : '',
    code: p => p ? p.short_code : '',
    details() {},
    refresh() {},
    dnd: el => el,
    checkEnded: () => checkEnded,
  });
  const byShift = {};
  for (const cell of grid.querySelectorAll('.wk-cell')) {
    const sid = cell.dataset?.session || cell.attrs?.['data-session'];
    if (!sid) continue;
    byShift[sid] = {
      pending: cell.querySelectorAll('.wk-pending').length,
      said: cell.querySelector('.wk-pending')?.attrs['aria-label'] ?? '',
      cellMarks: cell.querySelector('.wk-cell-mark')?.children.length ?? 0,
      issMarks: cell.querySelectorAll('.iss-mark').length,
      chipLabels: cell.querySelectorAll('.pchip[data-person]').map(c => c.attrs?.['aria-label'] || ''),
    };
  }
  return byShift;
};

out.whileChecking = inspectCells({
  scope: 'command_changes',
  stale_since: '2026-10-04T08:00:02Z',
  stale_shift_ids: ['s1'],
  findings,
}, false);

out.whenStopped = inspectCells({
  scope: 'command_changes',
  stale_since: '2026-10-04T08:00:02Z',
  stale_shift_ids: ['s1'],
  findings,
}, true);

out.whenSettled = inspectCells({
  findings: [
    {shift_id: 's1', person_id: null, severity: 'error', code: 'SKILL_GAP', message: 'Missing required skill'},
    {shift_id: 's2', person_id: 'p2', severity: 'error', code: 'REST_SHORT', message: 'Rest gap too short'},
  ],
}, false);
""",
    )
    # While checking: s1 shows only the neutral clock and zero stale issue markers; s2 keeps its marker.
    assert out['whileChecking']['s1']['pending'] == 1
    assert out['whileChecking']['s1']['cellMarks'] == 1
    assert out['whileChecking']['s1']['issMarks'] == 0
    assert all('breaks a rule' not in label for label in out['whileChecking']['s1']['chipLabels'])
    assert out['whileChecking']['s2']['pending'] == 0
    assert out['whileChecking']['s2']['issMarks'] == 1

    assert out['whileChecking']['s1']['said'] == 'Checking'

    # When stopped: s1's mandatory findings show again, and the clock stays to say that nothing checked the change.
    assert out['whenStopped']['s1']['pending'] == 1
    assert out['whenStopped']['s1']['said'] == 'Not checked since the last change'
    assert out['whenStopped']['s1']['issMarks'] >= 1

    # Once settled: clock disappears and settled markers render.
    assert out['whenSettled']['s1']['pending'] == 0
    assert out['whenSettled']['s1']['issMarks'] == 1
    assert out['whenSettled']['s2']['issMarks'] == 1


def test_one_clock_keeps_earlier_timestamp_across_save_and_check_and_resets_when_settled(client_modules):
    """Item 3: the elapsed clock keeps `Math.min(localSaveStart, serverStaleSince)` across saving (state 1) and
    pending checking (state 2) so it never steps backwards, and resets cleanly once checks settle."""
    out = _run_node(
        client_modules,
        {'r': 'rule_check_api.js'},
        r"""
const T0 = Date.parse('2026-10-04T08:00:10.000Z');
const T2 = Date.parse('2026-10-04T08:00:12.000Z');
const T_EARLIER = Date.parse('2026-10-04T08:00:05.000Z');
const T5 = Date.parse('2026-10-04T08:00:15.000Z');
const T_NEXT = Date.parse('2026-10-04T08:05:00.000Z');
const T_NEXT_SERVER = Date.parse('2026-10-04T08:05:03.000Z');

out.directLocalEarlier = r.checkClockStart(T0, '2026-10-04T08:00:12.000Z', T5) === T0;
out.directServerEarlier = r.checkClockStart(T0, '2026-10-04T08:00:05.000Z', T5) === T_EARLIER;
out.directServerOnly = r.checkClockStart(0, '2026-10-04T08:00:12.000Z', T5) === T2;
out.directFallback = r.checkClockStart(0, null, T5) === T5;

const clk = r.createSaveCheckClock();
// State 1: local save starts at T0.
const s1 = clk.start('rota-1', T0);
// State 2: server reply arrives at T2 with stale_since = T2 (2 s later); clock stays at T0.
const s2 = clk.since('rota-1', '2026-10-04T08:00:12.000Z', T5);
// Rapid second edit in the same pending cycle at T5 keeps T0.
const s3 = clk.start('rota-1', T5);
// Different rota does not inherit rota-1's local save start.
const other = clk.since('rota-2', '2026-10-04T08:00:12.000Z', T5);
// Settled: clear resets cleanly so a later unrelated save cycle starts at T_NEXT.
clk.clear('rota-1');
const nextStart = clk.start('rota-1', T_NEXT);
const nextReply = clk.since('rota-1', '2026-10-04T08:05:03.000Z', T5);
// Another tab's earlier server stale_since wins when earlier than local save start.
clk.clear('rota-1');
clk.start('rota-1', T0);
const earlierServer = clk.since('rota-1', '2026-10-04T08:00:05.000Z', T5);
const afterEarlier = clk.start('rota-1', T5);

out.cycle = {
  s1: s1 === T0,
  s2: s2 === T0,
  s3: s3 === T0,
  other: other === T2,
  nextStart: nextStart === T_NEXT,
  nextReply: nextReply === T_NEXT,
  earlierServer: earlierServer === T_EARLIER,
  afterEarlier: afterEarlier === T_EARLIER,
};
""",
    )
    assert out['directLocalEarlier'] is True
    assert out['directServerEarlier'] is True
    assert out['directServerOnly'] is True
    assert out['directFallback'] is True
    assert all(out['cycle'].values()), out['cycle']


def test_app_wires_shared_save_check_clock_without_bare_stale_since_reset():
    """Item 3 wiring: app.ts uses `createSaveCheckClock` instead of switching bare to `Date.parse(w.validation?.stale_since)`."""
    assert 'createSaveCheckClock' in APP_TS
    assert 'Date.parse(w.validation?.stale_since)||checkStarted' not in APP_TS
    assert 'saveCheckClock.start(' in APP_TS
    assert 'saveCheckClock.since(' in APP_TS
    assert 'saveCheckClock.clear(' in APP_TS


def test_published_week_view_check_ended_handles_null_workspace(client_modules):
    """Published-only Week views (`?edit=none`, `w === null`) must not crash when `scheduleGrid` calls `hooks.checkEnded?.()`."""
    check_ended_line = re.search(r'^\s*weekHooks\.checkEnded=(.+);$', APP_TS, re.M)
    assert check_ended_line is not None
    expr = check_ended_line.group(1)
    assert 'w!' not in expr, f'weekHooks.checkEnded must guard null w instead of using w!: {expr}'
    assert 'const checkStopFor=(w:Row|null|undefined)=>' in APP_TS

    out = _run_node(
        client_modules,
        {'pw': 'planner_week.js', 'rc': 'rule_check_api.js'},
        f"""
let checkStop = {{rota: 'rota-1', revision: 3, lead: 'x', cause: 'y', refused: false}};
const checkStopFor = (w) => w && checkStop?.rota === w.id && checkStop.revision === Number(w.revision) ? checkStop : null;
const checkUnstarted = 'rota-1:3';
const checkCancelled = 'rota-1:3';
const autoCheckKey = 'rota-1:3';
const checkStalled = () => true;
const {{checkIsOver}} = rc, draft = true, toCome = false, heldCheckJob = () => undefined;
const evalCheckEnded = (w) => ({expr})();

out.nullReturnsFalse = evalCheckEnded(null) === false;
out.undefReturnsFalse = evalCheckEnded(undefined) === false;
out.draftReturnsTrue = evalCheckEnded({{id: 'rota-1', revision: 3}}) === true;
out.checkStopNull = checkStopFor(null) === null;

const ctx = {{
  me: {{
    id: 'u0',
    person_id: 'p0',
    organisation: {{timezone: 'UTC', week_start: 6}},
    department: {{name: 'Clinical department'}},
  }},
  catalogues: {{
    people: [{{id: 'p1', display_name: 'Clinician A', short_code: 'CA'}}],
    services: [{{id: 'srv1', name: 'Outpatients'}}],
    locations: [{{id: 'loc1', name: 'Room 1'}}],
    categories: [],
    memberships: [],
    assignment_types: [{{id: 't1', name: 'Clinic', code: 'CL', colour: 'teal'}}],
  }},
  navigate() {{}},
}};
const period = {{unit: 'week', start: '2026-10-04', end: '2026-10-10', days: ['2026-10-04', '2026-10-05']}};
const publishedData = {{
  workspace: {{id: '', name: 'Published rota', status: 'published', revision: 1, starts_on: '2026-10-04', ends_on: '2026-10-10'}},
  shifts: [
    {{id: 's1', start: '2026-10-04T08:00:00Z', end: '2026-10-04T12:00:00Z', cancelled: false, locked: false,
      type_snapshot: {{id: 't1', name: 'Clinic', code: 'CL', colour: 'teal'}}, location_id: 'loc1',
      service_ids: ['srv1'], participants: [{{id: 'a-s1', person_id: 'p1', participation: 'independent'}}]}},
  ],
  coverage: [{{shift_id: 's1', required: 1, available: 1, gap: 0, open: 0, basic: 0}}],
  leave: [],
  wishes: [],
}};
const w = null;
const grid = pw.weekGrid(ctx, publishedData, publishedData.shifts, period, () => {{}}, {{
  editable: false,
  selected: new Set(),
  name: p => p ? p.display_name : '',
  code: p => p ? p.short_code : '',
  details() {{}},
  refresh() {{}},
  dnd: el => el,
  checkEnded: {expr},
  checking: false,
  fresh: true,
}});
out.renderedShifts = grid.querySelectorAll('.wk-cell').filter(c => (c.dataset?.session || c.attrs?.['data-session']) === 's1').length;
""",
    )
    assert out['nullReturnsFalse'] is True
    assert out['undefReturnsFalse'] is True
    assert out['draftReturnsTrue'] is True
    assert out['checkStopNull'] is True
    assert out['renderedShifts'] == 1
