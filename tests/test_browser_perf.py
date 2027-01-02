"""Client-side budgets: Schedule grid redraws at department scale (maintenance) and start-up reads in one request (maintenance)."""
import json
import os
import re
import pytest
from playwright.sync_api import expect  # noqa: F401

from .test_browser import TEST_PASSWORD, browser, bundle_file, live_server, new_context, sign_in, navigate, expect_loaded, wait_until, COUNT_WORK  # noqa: F401
from .test_browser_schedule import october, show, settled

pytestmark = pytest.mark.browser

WEEK = """async (findingCount) => {
  const m = await window.importBundle('planner_week.js');
  const days = Array.from({length: 7}, (_, i) => `2026-10-${String(4 + i).padStart(2, '0')}`);
  const people = Array.from({length: 150}, (_, i) => ({id: 'p' + i, display_name: 'Person ' + i}));
  const shifts = Array.from({length: 500}, (_, i) => {const d = days[i % 7];
    return {id: 's' + i, workspace_id: 'w', assignment_type_id: 't' + (i % 10), location_id: 'l', service_ids: ['v'],
      start: `${d}T08:00:00+02:00`, end: `${d}T12:00:00+02:00`, attributes: {},
      participants: [{id: 'a' + i, person_id: 'p' + (i % 150)}, {id: 'b' + i, person_id: 'p' + ((i + 7) % 150)}],
      type_snapshot: {name: 'Duty ' + (i % 10), definition: {fields: [], requirements: [{minimum: 1}]}}};});
  const findings = Array.from({length: findingCount}, (_, i) => ({shift_id: 's' + (i % 500), person_id: 'p' + (i % 150),
    severity: i % 3 ? 'warning' : 'error', code: 'RULE', message: 'Rule ' + (i % 20)}));
  let findingReads = 0;
  for (const [index, finding] of findings.entries()) {
    Object.defineProperty(findings, index, {get: () => { findingReads++; return finding; }});
  }
  const ctx = {me: {organisation: {timezone: 'Etc/GMT-2', week_start: 6}, person_id: null},
    catalogues: {people, services: [{id: 'v', name: 'Clinic'}], locations: [{id: 'l', name: 'Room'}], memberships: [], categories: [], assignment_types: []}};
  const data = {workspace: {id: 'perf', revision: 1, status: 'draft', starts_on: '2026-10-04', ends_on: '2026-10-11',
    validation: {findings, coverage: []}}, shifts, wishes: []};
  const hooks = {name: p => (p && p.display_name) || '', code: () => 'X', details: () => {}, dnd: n => n, proposal: null,
    editable: true, fresh: true, selected: new Set(), onSelect: () => {}, refresh: async () => {}, tallies: true};
  const period = {days, page: 0, has_previous: false, has_next: false, unit: 'week'};
  const draw = () => m.weekGrid(ctx, data, shifts, period, () => {}, hooks);
  draw();  // exercise the subsequent redraw of the same draft
  findingReads = 0;
  let root;
  const {created} = (""" + COUNT_WORK + """)(() => { root = draw(); });
  return {findingReads, created, chips: root.querySelectorAll('.pchip').length};
}"""


def test_week_redraw_budget(browser, live_server, h):
    """A redraw of 500 sessions indexes findings once for the names instead of scanning them for each name. Drawing
    the findings adds issue marks to the grid without building a second grid."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        none = page.evaluate(WEEK, 0)
        finding_count = 3000
        many = page.evaluate(WEEK, finding_count)
        assert many['chips'] >= 1000, many
        assert none['findingReads'] == 0
        # Allow a second pass over the findings. A scan per chip would visit each row hundreds of times.
        assert finding_count <= many['findingReads'] <= 2 * finding_count, many
        assert 0 < many['created'] < 2 * none['created'], (none, many)
    finally:
        context.close()


# A redraw of `sessions` sessions (over 7 days and 10 duty types, as WEEK), each holding one must fix and then
# could improves, `perSession` findings in all. Counts what a day's and a row's issue roll-up read: the view's
# properties (showAdvisory), and a session's start and duty snapshot (a day's and a row's place words read them).
ROLL_UP = """async ([sessions, perSession]) => {
  const m = await window.importBundle('planner_week.js');
  const days = Array.from({length: 7}, (_, i) => `2026-10-${String(4 + i).padStart(2, '0')}`);
  const people = Array.from({length: 150}, (_, i) => ({id: 'p' + i, display_name: 'Person ' + i}));
  const count = {props: 0, start: 0, snapshot: 0};
  const shifts = Array.from({length: sessions}, (_, i) => {const d = days[i % 7];
    const s = {id: 's' + i, workspace_id: 'w', assignment_type_id: 't' + (i % 10), location_id: 'l', service_ids: ['v'],
      end: `${d}T12:00:00+02:00`, attributes: {},
      participants: [{id: 'a' + i, person_id: 'p' + (i % 150)}, {id: 'b' + i, person_id: 'p' + ((i + 7) % 150)}]};
    const start = `${d}T08:00:00+02:00`, snapshot = {name: 'Duty ' + (i % 10), definition: {fields: [], requirements: [{minimum: 1}]}};
    Object.defineProperty(s, 'start', {enumerable: true, get: () => { count.start++; return start; }});
    Object.defineProperty(s, 'type_snapshot', {enumerable: true, get: () => { count.snapshot++; return snapshot; }});
    return s;});
  const findings = Array.from({length: sessions * perSession}, (_, i) => ({shift_id: 's' + (i % sessions),
    person_id: 'p' + (i % 150), severity: i < sessions ? 'error' : 'warning', code: 'RULE', message: 'Rule ' + i}));
  const ctx = {me: {organisation: {timezone: 'Etc/GMT-2', week_start: 6}, person_id: null},
    catalogues: {people, services: [{id: 'v', name: 'Clinic'}], locations: [{id: 'l', name: 'Room'}], memberships: [], categories: [], assignment_types: []}};
  const data = {workspace: {id: 'rollup', revision: 1, status: 'draft', starts_on: '2026-10-04', ends_on: '2026-10-11',
    validation: {findings, coverage: []}}, shifts, wishes: []};
  const hooks = {name: p => (p && p.display_name) || '', code: () => 'X', details: () => {}, dnd: n => n, proposal: null,
    editable: true, fresh: true, selected: new Set(), onSelect: () => {}, refresh: async () => {}, tallies: true};
  const period = {days, page: 0, has_previous: false, has_next: false, unit: 'week'};
  const draw = () => m.weekGrid(ctx, data, shifts, period, () => {}, hooks);
  draw();  // count the subsequent redraw of the same draft, as WEEK does
  const view = m.weekView, props = Object.getOwnPropertyDescriptor(view, 'props');
  let saved = props.value;
  Object.defineProperty(view, 'props', {configurable: true, enumerable: true,
    get: () => { count.props++; return saved; }, set: v => { saved = v; }});
  count.start = count.snapshot = 0;
  let root;
  try { root = draw(); }
  finally { Object.defineProperty(view, 'props', {...props, value: saved}); }
  const marks = sel => [...root.querySelectorAll(sel + ' .iss-mark')].map(n => n.getAttribute('aria-label'));
  return {...count, days: marks('.wk-day-top'), rows: marks('.wk-rowhead')};
}"""


def test_week_roll_up_reads_once_per_session(browser, live_server, h):
    """A day's and a row's issue roll-up read the view's Rule marks setting once per roll-up and build a session's
    place words once per session, so six findings on each of 500 sessions read no more than one finding each (issue
    846). Every finding of a session still names that session's place."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        one = page.evaluate(ROLL_UP, [500, 1])
        six = page.evaluate(ROLL_UP, [500, 6])
        # 2,500 more could improves, each in a day and a row roll-up: once per finding would add thousands of reads.
        grew = {k: six[k] - one[k] for k in ('props', 'start', 'snapshot')}
        assert max(grew.values()) < 50, (grew, {k: one[k] for k in grew})
        # Two sessions, each a must fix and two could improves: each of the three names its session's place.
        few = page.evaluate(ROLL_UP, [2, 3])
        assert len(few['days']) == len(few['rows']) == 2, few
        places = {'days': ['Duty 0 08:00–12:00', 'Duty 1 08:00–12:00'], 'rows': ['Sun 4 Oct', 'Mon 5 Oct']}
        for where, words in places.items():
            for place in words:
                assert sorted(label.count(f'({place} · ') for label in few[where]) == [0, 3], (place, few[where])
    finally:
        context.close()


@pytest.mark.parametrize('address', ['people', 'home'])
def test_boot_requests_parallel(browser, live_server, h, address):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        expect_loaded(page, 'home')
        seen = []
        page.on('request', lambda r: seen.append(r.url) if '/api/catalogues' in r.url else None)
        # Only the reloaded document's reads: the page left may still send a late background read (Home's setup
        # counts) before the reload commits.
        page.on('framenavigated', lambda f: seen.clear() if f == page.main_frame else None)
        # The address changes without a hashchange, so only the reload's boot reads: Home holds no deferred lists since
        # 063cbb959 (S7), so a hashchange to People would start their read before the reload.
        page.evaluate("a => {history.replaceState(null, '', '#' + a); location.reload();}", address)
        expect_loaded(page, address)
        # People: one full catalogue read, no lean one before it. Home: the lean read first (the rest follows the page).
        assert seen and ('boot=true' in seen[0]) == (address == 'home'), seen
        if address == 'people':
            assert len(seen) == 1, seen
    finally:
        context.close()


def _paths(seen):
    return [url.split('/', 3)[3].split('?')[0] for url in seen]


@pytest.mark.parametrize('opened_before', [False, True])
def test_boot_asks_for_the_page_beside_the_lists(browser, live_server, h, opened_before):
    """The account and live baseline precede the app code. Home's reads start beside the lean department lists,
    which already include the coordinator's visible contacts. At a remembered address all these reads precede
    the app code. Each is still asked for once."""
    context, page = sign_in(browser, live_server, 'coordinator')
    held, scripts, seen = [], [], []
    try:
        expect_loaded(page, 'home')
        page.route('**/api/catalogues?boot=true*', lambda route: held.append(route))
        page.route(bundle_file('app.js'), lambda route: scripts.append(route))
        page.on('request', lambda r: seen.append(r.url) if '/api/' in r.url else None)
        page.on('framenavigated', lambda f: seen.clear() if f == page.main_frame else None)
        page.wait_for_function("() => !!localStorage.getItem('rota.first-reads')")
        if not opened_before:
            page.evaluate("() => localStorage.removeItem('rota.first-reads')")
        page.reload(wait_until='commit')
        wait_until(page, lambda: scripts and {'api/me', 'api/pulse'} <= set(_paths(seen)), lambda: f'asked before the app: {seen}')
        first = {'api/home', 'api/home/rotas', 'api/schedule/sessions', 'api/calendar', 'api/content'}
        if not opened_before:
            scripts.pop().continue_()
        wait_until(page, lambda: held and first <= set(_paths(seen)), lambda: f'asked beside the lists: {seen}')
        expect(page.locator('#main[data-loaded-view]')).to_have_count(0)
        if opened_before:
            scripts.pop().continue_()
        held.pop().continue_()
        expect_loaded(page, 'home')
        expect(page.locator('#main .loading')).to_have_count(0)
        asked = _paths(seen)
        assert 'api/directory' not in asked, seen
        lean = [url for url in seen if '/api/catalogues?' in url and 'boot=true' in url]
        assert len(lean) == 1 and lean[0].endswith('/api/catalogues?boot=true&people_scope=department'), seen
        assert {path: asked.count(path) for path in {'api/me', 'api/pulse', *first}} == dict.fromkeys({'api/me', 'api/pulse', *first}, 1)
    finally:
        context.close()


def test_an_account_asked_for_before_another_sign_in_is_not_shown(browser, live_server, h):
    """The account asked for while the app loads is used only with the cookies it was asked with: after another sign-in
    in the meantime the app asks again and never shows the first person."""
    context, page = sign_in(browser, live_server, 'coordinator')
    scripts, seen = [], []
    try:
        expect_loaded(page, 'home')
        page.route(bundle_file('app.js'), lambda route: scripts.append(route))
        page.on('response', lambda r: seen.append(r.json()['roles']) if r.url.endswith('/api/me') else None)
        page.reload(wait_until='commit')
        wait_until(page, lambda: scripts and seen, 'the account was not asked for before the app')
        reply = context.request.post(live_server + '/auth/login', data={'username': 'staff', 'password': TEST_PASSWORD}, headers={'origin': live_server})
        assert reply.ok
        scripts.pop().continue_()
        expect_loaded(page, 'home')
        assert seen == [['coordinator'], ['staff']]
        expect(page.get_by_role('button', name=re.compile(r'^Account menu, .*Coordinator'))).to_have_count(0)
    finally:
        context.close()


def test_signed_out_the_sign_in_settings_come_with_the_account(browser, live_server, h):
    context = new_context(browser)
    page = context.new_page()
    scripts, seen = [], []
    try:
        page.route(bundle_file('app.js'), lambda route: scripts.append(route))
        page.on('request', lambda r: seen.append(r.url) if '/api/me' in r.url or '/api/pulse' in r.url or '/auth/' in r.url else None)
        page.goto(live_server, wait_until='commit')
        wait_until(page, lambda: scripts and sorted(_paths(seen)) == ['api/me', 'auth/config'], lambda: f'asked before the app: {seen}')
        scripts.pop().continue_()
        expect(page.get_by_label('Username or email', exact=True)).to_be_visible()
        assert sorted(_paths(seen)) == ['api/me', 'auth/config']
    finally:
        context.close()


MONTH = """async ([weeks, findingCount, agenda]) => {
  const m = await window.importBundle('planner_week.js');
  const start = Date.UTC(2026, 9, 4), days = Array.from({length: weeks * 7}, (_, i) => new Date(start + i * 864e5).toISOString().slice(0, 10));
  // A December-like department: 150 people, 10 duty types, about 17 sessions a day.
  const people = Array.from({length: 150}, (_, i) => ({id: 'p' + i, display_name: 'Person ' + i}));
  const shifts = Array.from({length: days.length * 17}, (_, i) => {const d = days[i % days.length];
    return {id: 's' + i, workspace_id: 'w', assignment_type_id: 't' + (i % 10), location_id: 'l', service_ids: ['v'],
      start: `${d}T08:00:00+02:00`, end: `${d}T12:00:00+02:00`, attributes: {},
      participants: [{id: 'a' + i, person_id: 'p' + (i % 150)}, {id: 'b' + i, person_id: 'p' + ((i + 7) % 150)}],
      type_snapshot: {name: 'Duty ' + (i % 10), definition: {fields: [], requirements: [{minimum: 1}]}}};});
  const findings = Array.from({length: findingCount}, (_, i) => ({shift_id: 's' + (i % shifts.length), person_id: 'p' + (i % 150),
    severity: i % 3 ? 'warning' : 'error', code: 'RULE', message: 'Rule ' + (i % 20)}));
  const ctx = {me: {organisation: {timezone: 'Etc/GMT-2', week_start: 6}, person_id: null},
    catalogues: {people, services: [{id: 'v', name: 'Clinic'}], locations: [{id: 'l', name: 'Room'}], memberships: [], categories: [], assignment_types: []}};
  const data = {workspace: {id: 'perf', revision: 1, status: 'draft', starts_on: days[0], ends_on: days.at(-1),
    validation: {findings, coverage: []}}, shifts, wishes: []};
  const hooks = {name: p => (p && p.display_name) || '', code: () => 'X', details: () => {}, dnd: n => n, proposal: null,
    editable: true, fresh: true, selected: new Set(), onSelect: () => {}, refresh: async () => {}, tallies: true};
  const period = {days, page: 0, has_previous: false, has_next: false, unit: 'month'};
  if (agenda) {
    let findingReads = 0;
    for (const finding of findings) {
      const {shift_id} = finding;
      Object.defineProperty(finding, 'shift_id', {get: () => { findingReads++; return shift_id; }});
    }
    const root = m.dayAgenda(ctx, shifts, period, () => {}, hooks, {data});
    return {findingReads, sessions: root.querySelectorAll('.ag-item').length,
      daysWithIssues: [...root.querySelectorAll('.ag-head')].filter(head => head.querySelector('.iss-mark')).length};
  }
  let startReads = 0;
  for (const shift of shifts) {
    const {start} = shift;
    Object.defineProperty(shift, 'start', {get: () => { startReads++; return start; }});
  }
  const root = m.weekGrid(ctx, data, shifts, period, () => {}, hooks);
  const sessions = [...root.querySelectorAll('.mo .wk-cell[data-session]')].reduce(
    (count, cell) => count + cell.dataset.session.split(' ').length, 0);
  return {startReads, sessions, nodes: root.getElementsByTagName('*').length};
}"""


def test_month_draw_grows_linearly_with_its_days(browser, live_server, h):
    """Month headers and lane cells read day buckets. Doubling the days and sessions must stay within a fixed
    number of start reads per session. A scan per day would add 70 reads per session in the longer draw alone."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        five = page.evaluate(MONTH, [5, 1500, False])
        ten = page.evaluate(MONTH, [10, 3000, False])
        assert (five['sessions'], ten['sessions']) == (595, 1190), (five, ten)
        assert ten['nodes'] > five['nodes'] > 0, (five, ten)
        # Include sort, label and weekly roll-up reads, with room for another pass over the sessions.
        for draw in (five, ten):
            assert draw['sessions'] <= draw['startReads'] <= 50 * draw['sessions'], draw
        assert five['startReads'] < ten['startReads'] <= 3 * five['startReads'], (five, ten)
    finally:
        context.close()


def test_phone_agenda_draws_findings_once(browser, live_server, h):
    """RESP-REVIEW: the phone agenda indexes findings by session and by day once per draw. Before, every day scanned
    every finding (with a search of its sessions for each) and every item scanned every finding again."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        none = page.evaluate(MONTH, [5, 0, True])
        finding_count = 15000
        many = page.evaluate(MONTH, [5, finding_count, True])
        assert none == {'findingReads': 0, 'sessions': 595, 'daysWithIssues': 0}
        assert many['sessions'] == none['sessions'] and many['daysWithIssues'] == 35, many
        # Bound a fixed number of passes over the findings. A scan per day or session exceeds this budget.
        assert 0 < many['findingReads'] <= 12 * finding_count, many
    finally:
        context.close()


RESOLVE = """async ([findingCount, inspect]) => {
  const m = await window.importBundle('planner_week.js');
  const shifts = Array.from({length: 500}, (_, i) => ({id: 's' + i, start: `2026-10-${String(4 + i % 28).padStart(2, '0')}T08:00:00+02:00`,
    participants: [{id: 'a' + i, person_id: 'p' + (i % 150)}], type_snapshot: {name: 'Duty', definition: {}}}));
  const findings = Array.from({length: findingCount}, (_, i) => ({shift_id: 's' + (i % 500), person_id: 'p' + (i % 150),
    severity: i % 3 ? 'warning' : 'error', code: 'RULE', message: 'Rule ' + (i % 20)}));
  const data = {workspace: {id: 'w', validation: {findings, coverage: []}}, shifts};
  if (inspect) {
    let sessionReads = 0;
    for (const finding of findings) {
      const {shift_id} = finding;
      Object.defineProperty(finding, 'shift_id', {get: () => { sessionReads++; return shift_id; }});
    }
    const issues = m.resolveQueue(data, null).length;  // before the return: its literal reads sessionReads first
    return {sessionReads, issues};
  }
  m.resolveQueue(data, null);  // warm up
  const t = performance.now();
  for (let k = 0; k < 5; k++) m.resolveQueue(data, null);
  return {ms: (performance.now() - t) / 5};
}"""


def test_resolve_queue_reads_each_sessions_findings_once(browser, live_server, h):
    """RESP-REVIEW: the planner counts what is left to resolve on every draw; findings are indexed by session once, not
    scanned again for every session (500 sessions × ~1,000 blocking findings at department scale). Counted, not timed:
    a scan per session reads each finding's session 500 times; a fixed number of passes stays within a small multiple."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        assert page.evaluate(RESOLVE, [0, True]) == {'sessionReads': 0, 'issues': 0}
        # Ten times a department's findings, so the old scan (500 × ~10,000) stands out from one pass over them.
        finding_count = 30000
        many = page.evaluate(RESOLVE, [finding_count, True])
        # One blocking finding names its session's own person on every third session (167 of 500).
        assert many['issues'] == 167, many
        assert 0 < many['sessionReads'] <= 12 * finding_count, many
    finally:
        context.close()


@pytest.mark.wall_benchmark
def test_resolve_queue_with_30000_findings_takes_about_as_long_as_with_none(browser, live_server, h, record_property):
    """The resolve queue's draw time beside the counted check above; advisory wall benchmark, never a merge gate."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        none = page.evaluate(RESOLVE, [0, False])
        many = page.evaluate(RESOLVE, [30000, False])
        print('resolve queue', {'no findings': none, '30,000 findings': many})
        record_property('none_ms', round(none['ms'], 1))
        record_property('many_ms', round(many['ms'], 1))
        slack = 3 if os.environ.get('CI') else 2
        assert many['ms'] <= none['ms'] * slack + 10, (none, many)
    finally:
        context.close()


DAY = """async ([findingCount, mode]) => {
  const m = await window.importBundle('schedule.js');
  const day = '2026-10-05', hours = Array.from({length: 20}, (_, i) => String(7 + (i % 12)).padStart(2, '0'));
  const people = Array.from({length: 150}, (_, i) => ({id: 'p' + i, display_name: 'Person ' + i}));
  // A busy day: 20 sessions, two people each; the rota's findings spread over 500 sessions, a few on these.
  const shifts = hours.map((h, i) => ({id: 's' + i, workspace_id: 'w', assignment_type_id: 't' + (i % 10), location_id: 'l', service_ids: ['v'],
    start: `${day}T${h}:00:00+02:00`, end: `${day}T${h}:45:00+02:00`, attributes: {},
    participants: [{id: 'a' + i, person_id: 'p' + i}, {id: 'b' + i, person_id: 'p' + (i + 20)}],
    type_snapshot: {name: 'Duty ' + (i % 10), definition: {fields: [], requirements: [{minimum: 1}]}}}));
  const findings = Array.from({length: findingCount}, (_, i) => ({shift_id: 's' + (i % 500), person_id: 'p' + (i % 150),
    severity: i % 3 ? 'warning' : 'error', code: 'RULE', message: 'Rule ' + (i % 20)}));
  const ctx = {me: {organisation: {timezone: 'Etc/GMT-2', week_start: 6}, person_id: null},
    catalogues: {people, services: [{id: 'v', name: 'Clinic'}], locations: [{id: 'l', name: 'Room'}], memberships: [], categories: [], assignment_types: []}};
  const data = {workspace: {id: 'w', revision: 1, status: 'draft', starts_on: day, ends_on: '2026-10-06', validation: {findings, coverage: []}}, shifts, wishes: []};
  const hooks = {name: p => (p && p.display_name) || '', code: () => 'X', details: () => {}, dnd: n => n, proposal: null,
    editable: true, fresh: true, selected: new Set(), onSelect: () => {}, refresh: async () => {}, tallies: true};
  const period = {days: [day], page: 0, has_previous: false, has_next: false, unit: 'day'};
  const draw = () => m.dayTimeline(ctx, data, shifts, period, () => {}, hooks, () => {}, document.createElement('div'));
  if (mode === 'inspect') {
    let sessionReads = 0, severityReads = 0;
    for (const finding of findings) {
      const {shift_id, severity} = finding;
      Object.defineProperty(finding, 'shift_id', {get: () => { sessionReads++; return shift_id; }});
      Object.defineProperty(finding, 'severity', {get: () => { severityReads++; return severity; }});
    }
    const {root} = draw();
    const issueCounts = [...root.querySelectorAll('.sd-bar[aria-label]')].map(
      bar => Number(bar.getAttribute('aria-label').match(/([0-9]+) issues?/)?.[1] || 0));
    return {sessionReads, severityReads, issueCounts};
  }
  draw();  // warm up
  if (mode === 'count') {
    const {created, layout} = (""" + COUNT_WORK + """)(() => draw());
    return {created, layout};
  }
  const t = performance.now();
  for (let k = 0; k < 5; k++) draw();
  return {ms: (performance.now() - t) / 5};
}"""


def test_day_view_reads_each_sessions_findings_once(browser, live_server, h):
    """RESP-REVIEW: the Day view indexes the check's findings by session once per draw; before, each of the day's
    sessions scanned every finding several times (its errors, each person's team check, its issue count). The counted
    draw reads each finding's session once and the severity only of findings on the day's 20 sessions (1,200 of 30,000);
    each bar still says its 20 blocking findings. Counted, not timed: ten times the findings (3,000 to 30,000, the same
    people with blocking findings on each session) builds the same elements and forces the same layout reads."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        few = page.evaluate(DAY, [3000, 'count'])
        many = page.evaluate(DAY, [30000, 'count'])
        assert few['created'] > 0 and many == few, (few, many)
        checked = page.evaluate(DAY, [30000, 'inspect'])
        assert checked == {'sessionReads': 30000, 'severityReads': 1200, 'issueCounts': [20] * 20}
    finally:
        context.close()


@pytest.mark.wall_benchmark
def test_day_view_with_30000_findings_draws_about_as_fast_as_with_none(browser, live_server, h, record_property):
    """The Day view's draw time beside the counted check above; advisory wall benchmark, never a merge gate."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        none = page.evaluate(DAY, [0, 'time'])
        many = page.evaluate(DAY, [30000, 'time'])
        print('day draw', {'no findings': none, '30,000 findings': many})
        record_property('none_ms', round(none['ms'], 1))
        record_property('many_ms', round(many['ms'], 1))
        slack = 3 if os.environ.get('CI') else 2
        assert many['ms'] <= none['ms'] * slack + 10, (none, many)
    finally:
        context.close()


RULE_MARKS = """async ([extra, check]) => {
  const m = await window.importBundle('planner_rules.js');
  // A department rota: 28 days, 1,000 sessions (500 on screen), 150 people; 600 ordinary marks, plus `extra` marks on
  // sessions and a duty that are not on screen (20 sessions each), which a scan of every mark per node read for every node.
  const days = Array.from({length: 28}, (_, i) => new Date(Date.UTC(2026, 9, 4 + i)).toISOString().slice(0, 10));
  const shifts = Array.from({length: 1000}, (_, i) => ({id: 's' + i, start: `${days[i % 28]}T08:00:00+02:00`, end: `${days[i % 28]}T12:00:00+02:00`, participants: []}));
  const mark = (n, o) => ({kind: 'template_line', rule_id: 'r' + (n % 5), rule_name: 'Rule ' + (n % 5), text: 'Mark ' + n, by: null, at: null,
    people: [], services: [], locations: [], types: [], days: null, sessions: [], global: false, ...o});
  const markers = [];
  for (let n = 0; n < 600; n++) markers.push(mark(n, n % 3 === 0 ? {people: ['p' + (n % 150)], days: [n % 28, (n + 3) % 28]}
    : n % 3 === 1 ? {sessions: [n % 500, (n * 7) % 1000]} : {days: [n % 28]}));
  for (let n = 0; n < extra; n++) markers.push(mark(600 + n, {sessions: Array.from({length: 20}, (_, k) => 500 + ((n + k * 25) % 500)), types: ['off-screen'], days: [n % 28]}));
  const id = 'perf-marks-' + extra;
  const map = {days, shifts: shifts.map(s => s.id), checked: true, fresh: true, rules: [], markers};
  const real = window.fetch;
  window.fetch = (url, o) => String(url).includes('/rule-map') ? Promise.resolve(new Response(JSON.stringify(map), {status: 200, headers: {'Content-Type': 'application/json'}})) : real(url, o);
  const ctx = {me: {identity_id: 'me', organisation: {timezone: 'Etc/GMT-2'}}, catalogues: {people: []}};
  const data = {workspace: {id, revision: 1, status: 'draft', name: 'Perf', starts_on: days[0], ends_on: '2026-11-01', validation: {findings: []}},
    shifts, current_fingerprint: 'f', current_availability_revision: 1};
  const hooks = {editable: true, canPropose: false, canRequestException: false, policy: () => undefined, sentence: () => '',
    changeForEveryone: () => {}, rotaChanges: () => {}, refresh: async () => {}};
  const body = document.createElement('div'), main = document.createElement('div');
  body.append(main); document.body.append(body);
  const targets = [
    ...Array.from({length: 500}, (_, i) => ({kind: 'session', label: 'S' + i, shift: 's' + i})),
    ...Array.from({length: 150}, (_, i) => ({kind: 'person', label: 'P' + i, person: 'p' + i, days: i % 2 ? [days[i % 28]] : []})),
    ...Array.from({length: 300}, (_, i) => ({kind: 'assignment', label: 'A' + i, person: 'p' + (i % 150), shift: 's' + i})),
    ...days.map(d => ({kind: 'day', label: d, day: d}))];
  const tagged = target => m.tag(document.createElement('div'), target);
  const nodes = targets.map(tagged);
  main.append(...nodes);
  const waitForSweep = async () => {
    for (let frame = 0; frame < 600 && main.dataset.rkRules === undefined; frame++) {
      await new Promise(resolve => requestAnimationFrame(resolve));
    }
    if (main.dataset.rkRules === undefined) throw new Error('Rule mark sweep did not finish');
  };
  // Before the map is requested, only the mount and the selection bar replacement can schedule a sweep.
  const measure = performance.measure;
  let mountSweeps = 0;
  try {
    performance.measure = function(name, ...args) {
      if (name === 'rk-decorate') mountSweeps++;
      return measure.call(this, name, ...args);
    };
    const bar = document.createElement('div');
    main.append(bar);
    m.mountRules(ctx, data, body, main, hooks);
    bar.replaceWith(document.createElement('div'));
    await Promise.resolve();  // deliver child-list mutations before queuing the frame checkpoint
    await new Promise(requestAnimationFrame);
    performance.measure = measure;
    const loaded = await m.loadRuleMap(data);
    let markerReads = 0;
    for (const [index, marker] of loaded.markers.entries()) {
      Object.defineProperty(loaded.markers, index, {get: () => { markerReads++; return marker; }});
    }
    m.mountRules(ctx, data, body, main, hooks);
    await waitForSweep();
    const runs = [];
    for (let k = 0; k < 3; k++) {
      markerReads = 0;
      delete main.dataset.rkRules;
      const replacement = tagged(targets[k]);
      nodes[k].replaceWith(replacement);
      nodes[k] = replacement;
      await waitForSweep();
      runs.push(markerReads);
    }
    let differences = 0;
    if (check) {
      // The scan this replaced, as it was: every node's marks must be the same marks in the same order.
      const di = d => days.indexOf(d), shiftDay = id => days[Number(id.slice(1)) % 28], si = id => map.shifts.indexOf(id);
      const old = t => {const d = t.day ? di(t.day) : t.shift ? di(shiftDay(t.shift)) : -1, on = x => d < 0 || !x.days || x.days.includes(d);
        return markers.filter(x => t.kind === 'day' ? !!x.days && x.days.includes(d) && !x.people.length && !x.services.length && !x.locations.length && !x.types.length
          : t.kind === 'person' ? x.people.includes(t.person) && (!t.days.length || !x.days || t.days.some(y => x.days.includes(di(y))))
          : t.kind === 'assignment' ? (x.people.includes(t.person) || x.sessions.includes(si(t.shift))) && on(x)
          : x.sessions.includes(si(t.shift)));};
      const label = xs => {const words = xs.map(x => `Own number: ${x.text}`);return xs.length === 1 ? words[0] : `${xs.length} exceptions: ${words.join('; ')}`;};
      targets.forEach((t, i) => {const want = old(t), got = nodes[i].querySelector(':scope>.rk-mark');
        if ((want.length ? label(want) : null) !== (got ? got.getAttribute('aria-label') : null)) differences++;});
    }
    return {mountSweeps, markerReads: Math.max(...runs), marked: main.querySelectorAll('.rk-mark').length, differences};
  } finally {performance.measure = measure; window.fetch = real; body.remove();}
}"""


def test_rule_marks_sweep_reads_indexes_not_every_mark_per_node(browser, live_server, h):
    """The sweep reads indexed candidates for each tagged node. A scan of the source markers per node would read
    the whole array 978 times per sweep, including markers on sessions that never appear on screen."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        few = page.evaluate(RULE_MARKS, [0, True])
        many = page.evaluate(RULE_MARKS, [6000, False])
        assert few['mountSweeps'] == many['mountSweeps'] == 1, (few, many)
        assert few['differences'] == 0 and few['marked'] > 300, few
        assert many['marked'] == few['marked'], (few, many)  # the extra marks name no session on screen
        assert few['markerReads'] <= 2 * 600, few
        assert many['markerReads'] <= 2 * 6600, many
    finally:
        context.close()


RULE_FINDINGS = """async () => {
  const m = await window.importBundle('planner_rules.js'), days = ['2026-10-04'];
  const rules = Array.from({length: 300}, (_, n) => ({id: 'r' + n, name: 'Rule ' + n, kind: 'max_duties', severity: 'mandatory', safety: false, off: false, adjusted: null,
    number: null, workspace_only: false, overrides: [], overridden_by: [], named: {people: [], services: [], locations: [], types: [], weekdays: null, dated: false},
    sessions: [], people: {p1: [[0, 1]]}, replaced: {}, days: [0], lines: [], status: {state: 'met', errors: 0, warnings: 0}}));
  const map = {days, shifts: [], checked: true, fresh: true, rules, markers: []}, real = window.fetch;
  window.fetch = (url, o) => String(url).includes('/rule-map') ? Promise.resolve(new Response(JSON.stringify(map), {status: 200, headers: {'Content-Type': 'application/json'}})) : real(url, o);
  let reads = 0;
  const findings = Array.from({length: 2000}, (_, n) => ({get rule_id() {reads++; return 'r' + (n % 299);}, person_id: n % 2 ? 'p1' : 'p2', severity: n % 3 ? 'warning' : 'error', message: 'Finding ' + n, code: 'X'}));
  const data = {workspace: {id: 'perf-findings', revision: 1, status: 'draft', name: 'Perf', starts_on: days[0], ends_on: '2026-10-05', validation: {findings}}, shifts: [], current_fingerprint: 'f', current_availability_revision: 1};
  const body = document.createElement('div'), main = document.createElement('div');
  body.append(main); document.body.append(body);
  try {
    await m.loadRuleMap(data);
    m.mountRules({me: {identity_id: 'me', organisation: {timezone: 'Etc/GMT-2'}}, catalogues: {people: []}}, data, body, main, {editable: true, canPropose: false, canRequestException: false,
      policy: () => undefined, sentence: () => '', changeForEveryone: () => {}, rotaChanges: () => {}, refresh: async () => {}});
    const card = () => {const box = document.createElement('div'); box.append(...m.ruleSummary({kind: 'person', label: 'P', person: 'p1', days})); return box.textContent;};
    reads = 0;
    const text = [card(), card(), card()];
    return {text: text[0], same: new Set(text).size === 1, reads};
  } finally {window.fetch = real; body.remove();}
}"""


def test_a_hover_card_reads_the_findings_once_per_check_not_per_rule(browser, live_server, h):
    """300 rules and 2,000 findings: each hover card read every finding for every rule (600,000 reads)."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        out = page.evaluate(RULE_FINDINGS)
        assert '300 rules apply' in out['text'] and out['same'], out
        assert out['reads'] <= 2 * 2000, out
    finally:
        context.close()


COLOUR_BY_RANK = """async (memberships) => {
  const m = await window.importBundle('planner_week.js'), dom = await window.importBundle('dom.js');
  const days = Array.from({length: 7}, (_, i) => `2026-10-${String(4 + i).padStart(2, '0')}`);
  // 150 people; each person's membership history (older ranks ended, the current one last).
  const per = Math.max(1, Math.round(memberships / 150));
  const rows = Array.from({length: 150 * per}, (_, i) => {const p = i % 150, k = Math.floor(i / 150), now = k === per - 1;
    return {id: 'm' + i, person_id: 'p' + p, category_id: 'c' + (now ? p % 6 : (p + k + 1) % 6), starts_on: now ? '2020-01-01' : '2010-01-01', ends_on: now ? null : '2019-12-31'};});
  let membershipReads = 0;
  for (const [index, row] of rows.entries()) {
    Object.defineProperty(rows, index, {get: () => { membershipReads++; return row; }});
  }
  const ctx = {me: {organisation: {timezone: 'Etc/GMT-2', week_start: 6}, person_id: null},
    catalogues: {people: Array.from({length: 150}, (_, i) => ({id: 'p' + i, display_name: 'Person ' + i})), services: [],
      memberships: rows, categories: Array.from({length: 6}, (_, i) => ({id: 'c' + i, name: 'Rank ' + i})), locations: [], assignment_types: []}};
  const s = {id: 's', assignment_type_id: 't', service_ids: ['v'], type_snapshot: {name: 'Duty'}};
  const was = m.weekView.colourBy; m.weekView.colourBy = 'role';
  try {
    const rule = m.colourRule(ctx, days, dom.legend('Key', true));
    const hues = [];
    for (let i = 0; i < 1000; i++) {
      hues.push(rule.seenChip(s, 'p' + (i % 150), document.createElement('span')));
    }
    return {membershipReads, hues: hues.slice(0, 6)};
  } finally { m.weekView.colourBy = was; }
}"""


def test_colour_by_rank_reads_each_persons_rank_once_per_draw(browser, live_server, h):
    """RESP-REVIEW S4: Colour by Rank finds each person's current rank from memberships indexed once per draw; before,
    every chip scanned every membership (1,000 chips × 200 memberships at department scale, more with history)."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'people')
        few_count, many_count = 150, 6000
        few = page.evaluate(COLOUR_BY_RANK, few_count)
        many = page.evaluate(COLOUR_BY_RANK, many_count)
        assert few_count <= few['membershipReads'] <= 2 * few_count, few
        assert many_count <= many['membershipReads'] <= 2 * many_count, many
        assert few['hues'] == many['hues'], (few, many)  # the same current rank either way
    finally:
        context.close()


# One element added at `selector` (a toast, a footer's word, a mark in a cell), styled at once, between two stamps in the
# trace (the page's virtual clock replaces performance.mark).
ADD_ONE = """([selector, name]) => {const at = document.querySelector(selector), s = document.createElement('span');
  getComputedStyle(at).color; console.timeStamp(name + ':before'); at.append(s); getComputedStyle(at).color;
  console.timeStamp(name + ':after'); s.remove();}"""
# As many plain elements as a large rota has, without its server work.
MANY = """n => {const box = document.createElement('div');
  for (let i = 0; i < n; i += 2) {const d = document.createElement('div'); d.append(document.createElement('span')); box.append(d);}
  document.querySelector('#schedule-view').append(box);}"""


@pytest.mark.parametrize('width', [1440, 1000])
def test_one_added_element_never_restyles_the_whole_page(browser, live_server, h, tmp_path, width):
    """A `:has()` rule whose subject names nothing made every toast, footer word and mark restyle the whole Schedule
    (tests/test_web_has_selectors.py names the rule): counted in elements, never in time."""
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': width, 'height': 1000})
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}")
        expect(page.locator('#schedule-view .pchip').first).to_be_visible()
        settled(page)
        many = 1000
        page.evaluate(MANY, many)
        places = {'cell': '#schedule-view .wk-cell', 'toast': '#toast-tray', 'footer': '.app-footer'}
        trace = tmp_path / 'styles.json'
        browser.start_tracing(page=page, path=str(trace), categories=['devtools.timeline'])
        for name, selector in places.items():
            page.evaluate(ADD_ONE, [selector, name])
        browser.stop_tracing()
        events = json.loads(trace.read_text(encoding='utf-8'))['traceEvents']
        at = {e['args']['data']['message']: e['ts'] for e in events if e['name'] == 'TimeStamp'}
        styled = {name: sum(e['args'].get('elementCount', 0) for e in events if e['name'] == 'UpdateLayoutTree'
                            and at[name + ':before'] <= e['ts'] <= at[name + ':after']) for name in places}
        print('RESTYLED', styled, 'on a page with', many, 'more elements')
        assert all(0 < n < many / 4 for n in styled.values()), styled
    finally:
        context.close()
