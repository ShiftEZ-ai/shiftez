"""The new Rules page and the new Schedule's Day view within DESIGN.md's page budgets on a large department: the largest
part of the page is painted within 2.5 s of loading its address, and the first press is answered within 200 ms. Both are
the browser's own figures (largest-contentful-paint, event timing), taken five times; the middle one counts. There is no
allowance for a slow machine: the nightly report gives the machine's own speed beside a failure.

Golden clinics also report single-sample navigation, assignment and Why times to visible DOM at three sizes, with the
reads, long tasks and save phases behind them.
The six-month staffing journey reports individual click times against nightly history.
Neither benchmark has a pass/fail time budget."""
import json
from datetime import date, timedelta
from itertools import cycle, pairwise
from statistics import median
from time import perf_counter, thread_time

import pytest
from playwright.sync_api import expect
from sqlalchemy import func, insert, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.job_slots import CHECK_KINDS, INTERACTIVE_KINDS
from apps.worker.main import heartbeat, process_one
from packages.contracts.schemas import SeriesDefinition
from packages.domain.conditions import active_rules
from packages.domain.time import local_midnight
from scripts.golden_department import day

from .browser_seed import storage_state
from .conftest import TEST_ZONE
from .synthetic_departments import seed_synthetic
from .test_browser import (  # noqa: F401
    PAGE_LOAD_MS, browser, drawn_duty, live_server, loaded_page, new_context, open_app, reads_settled, sign_in, wait_until,
)
from .test_browser_frontend_budget import WATCH_LONG_TASKS, department, record_long_tasks  # noqa: F401 -- a fixture
from .test_browser_rule_catalogue import flag
from .test_browser_schedule import checked
from .golden_worker_timings import observe_worker, phase_times

pytestmark = [pytest.mark.browser, pytest.mark.wall_benchmark]
LCP_MS = 2500
INP_MS = 200
TIMES = 5

# From the first script of the page on. A press counts from the pointer to the next paint; one under 16 ms has no entry of
# its own, but the first of a page always has.
WATCH = """() => { window.__paints = []; window.__presses = [];
  const keep = (type, list, more = {}) => new PerformanceObserver(l => list.push(...l.getEntries().map(e => e.duration || e.startTime))).observe({type, buffered: true, ...more});
  keep('largest-contentful-paint', window.__paints); keep('event', window.__presses, {durationThreshold: 16}); keep('first-input', window.__presses); }"""
PAINTED = '() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(done))))'


def opened(page, address, content):
    """Loads the address anew, with nothing kept from the page before, and says when its largest part was painted."""
    page.goto('about:blank')
    page.goto(address, wait_until='domcontentloaded')
    expect(content).to_be_visible(timeout=PAGE_LOAD_MS)
    reads_settled(page)
    page.evaluate(PAINTED)
    paints = page.evaluate('window.__paints')
    assert paints, 'the browser reported no paint'
    return paints[-1]


def pressed(page, control, shown):
    """Presses the control, waits for what it shows, and says how long the slowest part of the press waited for a paint."""
    control.click()
    expect(shown).to_be_visible(timeout=PAGE_LOAD_MS)
    page.evaluate(PAINTED)
    presses = page.evaluate('window.__presses')
    assert presses, 'the browser reported no press'
    return max(presses)


def within_budget(record_property, page, address, content, control, shown):
    page.add_init_script(f'({WATCH})()')
    paints, presses = zip(*((opened(page, address, content), pressed(page, control, shown)) for _ in range(TIMES)))
    for name, taken in (('lcp', paints), ('inp', presses)):
        record_property(f'{name}_ms', round(median(taken)))
        record_property(f'{name}_ms_each', ' '.join(f'{ms:.0f}' for ms in taken))
    assert median(paints) < LCP_MS and median(presses) < INP_MS, (
        f'largest paint {[round(ms) for ms in paints]} (middle under {LCP_MS}), first press {[round(ms) for ms in presses]} (middle under {INP_MS})')


@pytest.mark.parametrize('size', ['l', 'xl'])
def test_the_new_rules_page_opens_and_shows_a_rule_within_its_budget(browser, live_server, h, record_property, size):  # noqa: F811
    synthetic = seed_synthetic(h, size)
    flag(h, legacy=False)
    lines = {rule['id']: len(rule['lines']) for rule in (p['definition']['rule'] for p in synthetic.snapshot()['policies'])
             if rule['kind'] == 'catalogue'}
    longest = max(lines, key=lines.get)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        item = f'.wr-item[data-rule="{longest}"]'
        record_property('lines', lines[longest])
        within_budget(record_property, page, f'{live_server}/#rules?look=new', page.locator(f'{item}:not([aria-current])'),
                      page.locator(item), page.locator(f'.wr:has({item}[aria-current=true]) .wr-rule .wr-card').first)
    finally:
        context.close()


def test_the_new_day_view_opens_and_shows_a_session_within_its_budget(browser, live_server, h, department, record_property):  # noqa: F811
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        sessions = page.locator('#schedule-view:not([data-reading]) .wl-session[data-session]')
        within_budget(record_property, page, f"{live_server}/#schedule/day/2026-10-14?edit={department['id']}&look=new", sessions.first,
                      sessions.first.locator('button').first, page.locator('.wk-panel').first)
        record_property('sessions', sessions.count())
    finally:
        context.close()


# Clocked installs Playwright's virtual performance.now(). Native marks and resource entries
# share Chromium's navigation time origin. Stop at visible DOM, before Playwright's next poll.
WATCH_DOM = """(selector, click = true) => {
  const now = () => new PerformanceMark('sample').startTime;
  window.sample = null;
  function watch(start) {
    const observer = new MutationObserver(() => {
      const node = document.querySelector(selector);
      if (!node?.getClientRects().length || !node.checkVisibility({visibilityProperty: true})) return;
      observer.disconnect();
      window.sample = {start, end: now()};
    });
    observer.observe(document, {subtree: true, childList: true,
      attributeFilter: ['data-loaded-view', 'data-reading', 'aria-busy', 'hidden']});
  }
  if (click) window.addEventListener('click', () => watch(now()), {once: true, capture: true});
  else {
    const entries = [];
    const resources = new PerformanceObserver(list => entries.push(...list.getEntries()));
    resources.observe({type: 'resource', buffered: true});
    // A status read can already be in the records drained by the Put sample.
    window.timings = () => { entries.push(...resources.takeRecords()); return entries; };
    if (selector) watch(0);
  }
}"""


PUT = '.wg-bench .wg-pbody:not([aria-busy=true]) button.wg-put[aria-label^="Put "]'


def watched_gap(page, shift):
    gap = page.locator(f'.wk-grid .pchip.gap[data-shift="{shift}"]').first
    expect(page.locator(PUT)).to_have_count(0)
    page.evaluate(WATCH_DOM, PUT)
    return gap


def put_first(page, shift, record_property, index=1):
    """Time from the actual click. Report redraws too, including a fallback that keeps zero cells."""
    button = page.locator(PUT).first
    person = button.evaluate("b => b.closest('[data-bench-person]').dataset.benchPerson")
    # The optimistic Saving pill has no assignment id. Wait for this person's committed chip.
    chip = f'.wk-grid .pchip[data-assignment][data-shift="{shift}"][data-person="{person}"]'
    page.evaluate("""() => {
      const view = document.querySelector('#schedule-view');
      window.beforeSave = {view, cells: [...view.querySelectorAll('.wk-cell[data-session]')]};
    }""")
    page.evaluate(WATCH_DOM, chip)
    with page.expect_response(lambda r: r.url.endswith('/api/commands') and
                              r.request.post_data_json['kind'] == 'shift.update', timeout=60000) as response:
        button.click()
    assert response.value.ok
    record_property(f'save_{index}_ms', visible_ms(page, chip))
    reads_settled(page)
    result = page.evaluate("""() => {
      const {view, cells} = window.beforeSave;
      const {start, end} = window.sample, ms = n => Math.round(n * 10) / 10;
      const replies = window.timings().filter(r => r.startTime >= start && r.startTime <= end &&
        new URL(r.name).pathname === '/api/commands'), [reply] = replies;
      // The phases add up to the save. The server's own times overlap the wait, and its app time includes the database.
      return {same: view === document.querySelector('#schedule-view'), total: cells.length,
              kept: cells.filter(c => c.isConnected).length, commands: replies.length,
              ...reply && {click_to_request_ms: ms(reply.requestStart - start),
                request_to_response_ms: ms(reply.responseStart - reply.requestStart),
                response_transfer_ms: ms(reply.responseEnd - reply.responseStart), response_to_dom_ms: ms(end - reply.responseEnd),
                ...Object.fromEntries(reply.serverTiming.map(t => [`server_${t.name}_ms`, t.duration]))}};
    }""")
    assert result['total'] > 1
    assert result.get('response_to_dom_ms', -1) >= 0, result
    for key, value in result.items():
        record_property(f'save_{index}_{key}', value)
    return person, chip, response.value


def visible_ms(page, selector):
    expect(page.locator(selector).first).to_be_visible(timeout=PAGE_LOAD_MS)
    sample = page.wait_for_function('() => window.sample', timeout=PAGE_LOAD_MS).json_value()
    assert sample['end'] > sample['start']
    return round(sample['end'] - sample['start'], 1)


def cold_resources(page, name, record_property, draft=None):
    """One snapshot for scripts, a draft's reads and Rules reads: timings() drains pending observer records."""
    metrics = page.evaluate("""([rules, draft]) => {
      const end = window.sample.end;
      const entries = window.timings().filter(r => r.responseEnd <= end).map(r => [r, new URL(r.name)]);
      // Keep URLs here. Count every completed attempt, reporting phases for the last to finish.
      const reads = entries.filter(([, url]) => url.origin === location.origin && url.pathname.startsWith('/api/'));
      const metrics = {scripts: entries.filter(([, url]) => url.pathname.endsWith('.js')).length, api_reads: reads.length};
      const ms = n => Math.round(n * 10) / 10;
      function read(key, path, matches = () => true, detail = false) {
        const hits = reads.filter(([, url]) => url.pathname === path && matches(url.searchParams));
        metrics[key + '_count'] = hits.length;
        if (!hits.length) return 0;
        const [last] = hits.reduce((a, b) => a[0].responseEnd > b[0].responseEnd ? a : b);
        metrics[key + '_response_end_ms'] = ms(last.responseEnd);
        if (detail) {
          metrics[key + '_start_ms'] = ms(last.startTime);
          metrics[key + '_request_start_ms'] = ms(last.requestStart);
          metrics[key + '_response_start_ms'] = ms(last.responseStart);
          metrics[key + '_encoded_bytes'] = last.encodedBodySize;
        }
        return last.responseEnd;
      }
      if (draft) {
        // A window counts every page of its parts. Which reply the page used is not observable here.
        const rota = '/api/workspaces/' + draft, part = name => q => q.get('part') === name;
        metrics.data_to_visible_ms = ms(end - Math.max(
          read('list', '/api/workspaces'), read('draft', rota), read('published', '/api/schedule/sessions'),
          read('shifts', rota + '/parts', part('shifts')), read('validation', rota + '/parts', part('validation'))));
      }
      if (!rules) return metrics;
      // Boot, store.ready and the live list are awaited. This gap includes any other work before visibility.
      const live = q => !q.has('workspace_id') && !q.has('baseline_id');
      const lastData = Math.max(
        read('me', '/api/me'), read('pulse', '/api/pulse'), read('leave_types', '/api/leave-types'),
        read('catalogues_full', '/api/catalogues', q =>
          !['active_only', 'boot', 'counts_only', 'include', 'known'].some(k => q.has(k)), true),
        read('tree_views', '/api/table-views', q => q.get('table') === 'rule-tree', true),
        read('catalogue', '/api/rules/catalogue', live, true),
        read('questions', '/api/rules-explained', q =>
          live(q) && q.get('group_by') === 'question' && !q.has('rule_ids'), true));
      metrics.data_to_visible_ms = ms(end - lastData);
      read('catalogues_active', '/api/catalogues', q => q.get('active_only') === 'true', true);
      read('directory', '/api/directory');
      read('capabilities', '/api/policies/capabilities');
      read('floors', '/api/organisation/compliance-floors');
      read('conversions', '/api/rules/catalogue/conversions');
      return metrics;
    }""", [name == 'rules', draft])
    for key, value in metrics.items():
        record_property(f'cold_{name}_{key}', value)
    assert metrics['scripts'] > 0
    assert not draft or metrics['draft_count'] > 0
    if name == 'rules':
        for key in ('catalogue', 'questions'):
            assert metrics[f'{key}_count'] > 0, key
            assert 0 < metrics[f'{key}_start_ms'] <= metrics[f'{key}_response_end_ms'], key
        assert metrics['data_to_visible_ms'] >= 0


def assign_twice(page, targets, record_property):
    saved = {}
    for index, shift in enumerate(targets, 1):
        watched_gap(page, shift).click()
        record_property(f'tray_{index}_ms', visible_ms(page, PUT))
        record_long_tasks(page, f'tray_{index}', record_property)
        saved[shift], _, _ = put_first(page, shift, record_property, index)
        record_long_tasks(page, f'save_{index}', record_property)
        everyone = page.locator('.wg-bench').get_by_role('button', name='Everyone', exact=True)
        if everyone.is_visible():
            everyone.click()
    return saved


def why_twice(page, shift, record_property):
    """Why for one open place, asked once, then shown again from the panel that kept the answer."""
    watched_gap(page, shift).click()
    expect(page.locator(PUT).first).to_be_visible(timeout=PAGE_LOAD_MS)
    page.locator('.wg-bench button.wg-name[aria-label$="Open the session"]').click()
    panel = page.locator('.wk-panel')
    # The tab keeps its rows mounted while hidden: only an exposed explanation ends a sample.
    answer = ('.wk-panel [role=tabpanel]:not([hidden]) .why-group[aria-label^="Could work here ("] '
              '.why-row > .why-text:not(:empty)')
    asked, shown = [], []
    page.on('request', lambda r: asked.append(r) if r.url.partition('?')[0].endswith('/api/planner/why') else None)
    for name in ('first', 'repeat'):
        panel.get_by_role('tab', name='Session', exact=True).click()
        expect(page.locator(answer)).to_have_count(0)
        reads_settled(page)
        page.evaluate(WATCH_DOM, answer)
        panel.get_by_role('tab', name='Why', exact=True).click()
        record_property(f'why_{name}_ms', visible_ms(page, answer))
        record_long_tasks(page, f'why_{name}', record_property)
        reads_settled(page)
        shown.append(panel.locator('.why-list').inner_text())
    request, = asked
    assert request.post_data_json['shift_ids'] == [shift]
    session, = request.response().json()['sessions']
    free = [row['display_name'] for row in session['rows'] if row['group'] == 'free']
    group = panel.get_by_role('region', name=f'Could work here ({len(free)})', exact=True)
    expect(group.locator('.why-row strong').first).to_have_text(free[0])
    assert shown[0] == shown[1]


def golden_clinic(h, size, record_property):
    flag(h, legacy=False)
    clinic = seed_synthetic(h, size, 'clinic', seed=0)
    draft = checked(h, clinic.receipt['workspace'])
    sessions = clinic.sessions()
    assert len(sessions) == clinic.spec['session_count']
    record_property('sessions', len(sessions))
    return draft, sessions


@pytest.mark.parametrize('size', ['s', 'm', 'l'])
def test_golden_clinic_routes_and_consecutive_saves(browser, live_server, h, record_property, size):  # noqa: F811
    """Fresh signed-in contexts (browser cold, server shared), then two edits and one Why in the same Week."""
    draft, sessions = golden_clinic(h, size, record_property)
    # Wednesday has two places so the next edit also exercises leaving the filtered People tray.
    targets = [sessions['clinic-0-mid', day(offset)]['id'] for offset in (2, 3)]
    auth = {role: storage_state(live_server, h.client(role).cookies, harness=h, role=role) for role in ('coordinator', 'admin')}
    assert all(auth.values())
    grid = '#schedule-view:not([data-reading])'
    edit = f"{day(2)}?edit={draft['id']}&look=new"
    routes = [
        ('month', f'schedule/month/{edit}', f'{grid} .wl-month .wl-line[data-session]'),
        ('people_days', f'schedule/people/{edit}', f'{grid} .people-grid [data-row-person]'),
        ('settings', 'configuration', '.setup-steps'),
        ('admin_settings', 'configuration/department',
         '.config-pane[data-kind=department] [data-setting=department_name] input:read-write:valid'),
        ('requests', 'requests', '.requests .dt-body[aria-busy=false]'),
        ('rules', 'rules?look=new', '.wr-item[data-rule]'),
        ('people', 'people', 'tbody tr[data-row]'),
        ('home', 'home', '.home-needs :is(.home-needs-list, .home-clear)'),
        ('week', f'schedule/week/{edit}', f'{grid} .wk-grid .pchip.gap[data-shift="{targets[0]}"]'),
    ]
    for name, route, content in routes:
        selector = f'#main[data-loaded-view="{loaded_page(route)}"] {content}'
        role = 'admin' if name == 'admin_settings' else 'coordinator'
        context = new_context(browser, storage_state=auth[role], todays_look=False)
        try:
            context.add_init_script(f'({WATCH_LONG_TASKS})()')
            context.add_init_script(f'({WATCH_DOM})({json.dumps(selector)}, false)')
            page = open_app(context, live_server, route)
            record_property(f'cold_{name}_ms', visible_ms(page, selector))
            record_long_tasks(page, f'cold_{name}', record_property)
            cold_resources(page, name, record_property, draft['id'] if route.startswith('schedule/') else None)
            expect(page.locator('#main [role=alert]')).to_have_count(0)
            if name == 'week':
                reads_settled(page)
                saved = assign_twice(page, targets, record_property)
                why_twice(page, sessions['clinic-0-mid', day(1)]['id'], record_property)
        finally:
            context.close()
    actual = {s['id']: [p['person_id'] for p in s['participants']] for s in h.detail(draft)['shifts']}
    for shift in targets:
        assert actual[shift] == [saved[shift]]


def run_worker(engine, kinds, record_property, name):
    """One real claim through process_one return, including persistence and cleanup, excluding queue delay."""
    with observe_worker(kinds) as marks:
        cpu = thread_time()
        started = perf_counter()
        assert process_one(engine, kinds=kinds, recovered=lambda: marks.update(claim=perf_counter()))
        ended = perf_counter()
        cpu = thread_time() - cpu
    record_property(name, round((ended - started) * 1000, 1))
    for phase, ms in phase_times(marks, started, ended, cpu).items():
        record_property(f'{name.removesuffix("_ms")}_{phase}_ms', ms)


def worker_choices(page, shift, engine, record_property):
    gap = watched_gap(page, shift)
    with page.expect_response(lambda r: r.url.endswith('/api/planner/fill-options?async_options=true'),
                              timeout=PAGE_LOAD_MS) as queued:
        gap.click()
    assert queued.value.status == 202 and queued.value.request.post_data_json['shift_id'] == shift
    job = queued.value.json()['job']
    assert job['kind'] == 'fill_options' and job['status'] == 'queued'
    status = f"/api/jobs/{job['id']}/status"
    replies = []

    def received(response):
        if response.url.endswith(status):
            replies.append(response)

    page.on('response', received)
    try:
        run_worker(engine, INTERACTIVE_KINDS, record_property, 'fill_options_worker_ms')
        # A provisional page can offer a real choice. Keep that first time, then let the final ordering land.
        record_property('tray_1_ms', visible_ms(page, PUT))
        wait_until(page, lambda: replies and replies.pop(0).json()['job']['status'] == 'succeeded',
                   'The tray never received the completed candidate check')
        reads_settled(page)
    finally:
        page.remove_listener('response', received)


# Arm while the worker is held. The result can be visible before Python even reads the stored count.
WATCH_CHECK = r"""shift => {
  const view = document.querySelector('#schedule-view'), grid = view.querySelector('.wk-grid');
  const cells = [...grid.querySelectorAll('.wk-cell[data-session]')];
  const untouched = cells.filter(c => !c.dataset.session.split(/\s+/).includes(shift));
  const message = () => document.querySelector('.wg-bench .wg-done .truncate');
  const visible = n => n?.getClientRects().length && n.checkVisibility({visibilityProperty: true});
  if (!untouched.length || untouched.length === cells.length || !visible(message()) ||
      !message().textContent.includes('Checking the rest of the rota')) throw Error('Missing pending Week edit');
  const now = () => new PerformanceMark('check').startTime;
  const pending = now();
  const observer = new MutationObserver(() => {
    const node = message();
    const match = node?.textContent.match(/ (?:Rota check passed|(\d+) must fix left in the rota)\.$/);
    if (!match || !visible(node)) return;
    const end = now();
    observer.disconnect();
    const current = document.querySelector('#schedule-view'), week = current?.querySelector('.wk-grid');
    window.completedCheck = {pending, end, errors: Number(match[1] || 0),
      same_view: view === current, same_grid: grid === week, untouched: untouched.length,
      kept: untouched.filter(c => week?.contains(c)).length};
  });
  observer.observe(document, {subtree: true, childList: true, characterData: true,
    attributeFilter: ['hidden', 'class', 'style', 'data-reading']});
}"""


def validation_response_ms(resources, jobs, sample, job_id, workspace_id, revision):
    """Pair only serial reads of this exact status endpoint. Resource Timing has no job body."""
    if len(resources) != len(jobs):
        return None
    previous = 0
    matches = []
    for (start, end), job in zip(sorted(resources), jobs, strict=True):
        if not previous < start <= end:
            return None  # Overlap makes response order ambiguous.
        previous = end
        if not sample['pending'] <= end <= sample['end']:
            continue
        delta = job.get('delta') or {}
        if (job.get('id') == job_id and job.get('kind') == 'validation' and job.get('status') == 'succeeded'
                and job.get('workspace_id') == workspace_id and delta.get('kind') == 'complete_check'
                and delta.get('workspace_id') == workspace_id and delta.get('revision') == revision
                and delta.get('stale') is False and delta.get('partial') is False
                and (delta.get('validation') or {}).get('error_count') == sample['errors']):
            matches.append(end)
    return round(sample['end'] - matches[0], 1) if len(matches) == 1 else None


@pytest.mark.parametrize('size', ['s', 'm', 'l'])
def test_golden_clinic_week_save_with_worker(browser, h, request, record_property, size):  # noqa: F811
    """One controlled worker pass per job. Click-to-check includes the deliberate hold for pending assertions."""
    # live_server otherwise disables the worker health endpoint at app construction.
    h.live_worker = True
    server = request.getfixturevalue('live_server')
    draft, sessions = golden_clinic(h, size, record_property)
    shift = sessions['clinic-0-mid', day(3)]['id']  # One open place, so no second candidate check.
    engine = h.app.state.engine
    heartbeat(engine, ping=False)
    route = f"schedule/week/{day(3)}?edit={draft['id']}&look=new"
    context, page = sign_in(browser, server, 'coordinator', route=route, todays_look=False)
    try:
        selector = f'#schedule-view:not([data-reading]) .wk-grid .pchip.gap[data-shift="{shift}"]'
        expect(page.locator(selector).first).to_be_visible(timeout=PAGE_LOAD_MS)
        reads_settled(page)
        page.evaluate(f'({WATCH_DOM})(null, false)')  # Start resource timing without a navigation sample.
        worker_choices(page, shift, engine, record_property)
        heartbeat(engine, ping=False)
        finished = []

        def status_read(read):
            if read.url.endswith('/status'):
                finished.append(read)

        page.on('requestfinished', status_read)
        person, chip, response = put_first(page, shift, record_property)
        saved = response.json()
        revision = draft['revision'] + 1
        assert saved['shift_id'] == shift and response.request.post_data_json['expected_fingerprint']
        assert saved['workspace']['id'] == draft['id'] and saved['workspace']['revision'] == revision
        assert saved['validation']['scope'] == 'command_changes' and saved['validation']['stale_since']
        assert shift in saved['validation']['stale_shift_ids']
        done = page.locator('.wg-bench .wg-done')
        expect(done).to_contain_text('Checking the rest of the rota', timeout=PAGE_LOAD_MS)
        assignment = page.locator(chip).first.get_attribute('data-assignment')
        job_id = saved['delta']['validation_job_id']
        with transaction(engine) as db:
            row = db.scalars(select(m.Assignment).where(m.Assignment.shift_id == shift)).one()
            assert (row.id, row.person_id) == (assignment, person)
            job = db.get(m.Job, job_id)
            assert (job.workspace_id, job.kind, job.status) == (draft['id'], 'validation', 'queued')
            assert job.input_snapshot['validation_basis'] == 'current'
            assert job.input_snapshot['workspace']['revision'] == revision

        # Take both observations on the click's native Chromium clock. Neither is a production queue wait.
        page.evaluate(WATCH_CHECK, shift)
        since_click = "() => new PerformanceMark('check').startTime - window.sample.start"
        record_property('click_to_controlled_validation_start_ms', round(page.evaluate(since_click), 1))
        run_worker(engine, CHECK_KINDS, record_property, 'validation_worker_ms')
        with transaction(engine) as db:
            job = db.get(m.Job, job_id)
            rota = db.get(m.Workspace, draft['id'])
            assert job.status == 'succeeded' and job.result['checked_revision'] == rota.revision == revision
            assert job.input_fingerprint == job.result['fingerprint'] == rota.validation['fingerprint']
            assert not rota.validation.get('scope') and 'stale_since' not in rota.validation
            assert 'stale_shift_ids' not in rota.validation
            errors = rota.validation['error_count']
        record_property('click_to_durable_validation_observed_ms', round(page.evaluate(since_click), 1))
        expect(done).to_contain_text(f'{errors} must fix left in the rota' if errors else 'Rota check passed',
                                     timeout=PAGE_LOAD_MS)
        record_property('click_to_validation_message_observed_ms', round(page.evaluate(since_click), 1))
        expect(page.locator(chip).first).to_have_attribute('data-assignment', assignment)
        # Live events wake awaitJob's ordinary GET. ?events=true belongs to the Auto-schedule panel.
        status = f'{server}/api/jobs/{job_id}/status'
        sample, resources = page.evaluate("""url => [window.completedCheck, window.timings()
          .filter(r => r.name === url && r.initiatorType === 'fetch')
          .map(r => [r.startTime, r.responseEnd])]""", status)
        assert sample and sample['errors'] == errors and sample['pending'] <= sample['end']
        for key in ('same_view', 'same_grid', 'untouched', 'kept'):
            record_property(f'validation_{key}', sample[key])
        page.remove_listener('requestfinished', status_read)
        replies = [r.response() for r in finished if r.url == status]
        jobs = [r.json().get('job') or {} if r and r.status == 200 and r.request.method == 'GET' else {}
                for r in replies]
        ms = validation_response_ms(resources, jobs, sample, job_id, draft['id'], revision)
        record_property('validation_response_matched', ms is not None)
        if ms is not None:
            record_property('validation_response_to_dom_ms', ms)
    finally:
        context.close()


def staffing_inputs(h, people, start, end):
    """Keep all series defaults available. Four other candidates are restricted each morning and 16 are on leave."""
    from .test_backend_reads_scale import insert_read_policies
    from .test_rule_map import rule

    # Defaults 0–79 work in history, 0–31 and 80 in the draft. The weekly limits allow their 28-hour weeks.
    data = {'workspace': h.seed}
    policies = [rule(data, 'Rest between duties', {'kind': 'min_rest', 'hours': 11}),
                rule(data, 'Weekly hours', {'kind': 'max_hours', 'hours': 40, 'window': 'week'})]
    policies += [rule(data, f'Weekly hours {i}', {'kind': 'max_hours', 'hours': 30 + i % 10, 'window': 'week'},
                      {'person_id': person}) for i, person in enumerate(people[32:49])]
    policies += [rule(data, f'Morning restriction {i}', {'kind': 'restriction'},
                      {'person_id': person, 'weekdays': [i % 7], 'end_time': '12:00'})
                 for i, person in enumerate(people[81:109])]
    insert_read_policies(h, policies)

    # Rotate through a separate pool so leave and restrictions always block distinct candidates.
    pool = cycle(people[109:])
    leave = []
    for day in range((end - start).days):
        on = local_midnight(start + timedelta(days=day), TEST_ZONE)
        leave.extend({'person_id': next(pool), 'department_id': h.seed['department_id'],
                      'kind': 'recorded_leave', 'private_reason': 'Synthetic leave', 'recorded_by': h.seed['identities']['coordinator'],
                      'start': on, 'end': on + timedelta(days=1)} for _ in range(16))
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(insert(m.Availability), leave)
        db.get(m.Organisation, h.seed['organisation_id']).availability_revision += 1


def six_month_rota(h, record_property):
    """March–May published, June–August in one draft. The API expands and checks every session."""
    from .test_pending_edit_delta_bounds import extra_people, single_clinic
    from .unit_seed import fast_publish

    people = extra_people(h, 260 - len(h.seed['people']), h.seed['people'][0])
    duty, hall = single_clinic(h, staff=2)
    # Forty staffed daily sessions for history. The draft uses sixteen plus a four-week series short one person.
    start, end = date(2027, 3, 1), date(2027, 9, 1)
    staffing_inputs(h, people, start, end)
    series = []
    with transaction(h.app.state.engine, write=True) as db:
        for i in range(41):
            gap = i == 40
            definition = SeriesDefinition(timezone=TEST_ZONE, anchor=start, service_ids=h.seed['services'][:1],
                days=[{'weekday': d, 'start_time': '08:00', 'end_time': '12:00'} for d in range(7)],
                default_person_ids=people[2 * i:2 * i + (1 if gap else 2)], usual_assignees_fixed=False)
            series.append(m.uid())
            db.add(m.RecurringSeries(id=series[-1], department_id=h.seed['department_id'], name=f'Synthetic {i}',
                assignment_type_id=duty, location_id=hall, starts_on=start, ends_on=date(2027, 6, 29) if gap else None,
                definition=definition.model_dump(mode='json')))

    def create(first, last, ids):
        return h.command('coordinator', 'workspace.create', {'name': f'Synthetic {first}', 'starts_on': first,
            'ends_on': last, 'series_ids': ids}, hydrate_validation=False)['workspace']

    months = ['2027-03-01', '2027-04-01', '2027-05-01', '2027-06-01']
    for first, last in pairwise(months):
        fast_publish(h, create(first, last, series[:40]))
    w = create(months[-1], end.isoformat(), [*series[:16], series[-1]])
    with transaction(h.app.state.engine) as db:
        published = [len(snapshot['shifts']) for snapshot in db.scalars(select(m.Publication.snapshot).where(
            m.Publication.department_id == h.seed['department_id'], m.Publication.current).order_by(m.Publication.starts_on))]
        leave = db.scalar(select(func.count()).select_from(m.Availability).where(
            m.Availability.department_id == h.seed['department_id'], m.Availability.kind == 'recorded_leave'))
    assert published == [1240, 1200, 1240]
    data = h.snapshot(w)
    rules = active_rules(data)
    counts = {'people': len(data['people']), 'published_sessions': sum(published), 'draft_sessions': len(data['focus_ids']),
              'recorded_leave': leave, 'active_rules': len(rules),
              'person_rules': sum(bool(p['definition']['scope'].get('person_id')) for p in rules)}
    assert counts == {'people': 260, 'published_sessions': 3680, 'draft_sessions': 1500,
                      'recorded_leave': 2944, 'active_rules': 47, 'person_rules': 45}
    # The picker loads the draft plus neighbouring dates, not all six months of leave.
    counts['snapshot_leave'] = sum(row['kind'] == 'recorded_leave' for row in data['availability'])
    assert counts['snapshot_leave'] >= 1472  # 16 per day across the 92-day draft.
    for name, value in counts.items():
        record_property(name, value)
    gaps = {s['id']: s['participants'][0]['person_id'] for s in data['shifts']
            if s.get('series_id') == series[-1] and len(s['participants']) == 1}
    assert len(gaps) == 28
    return w, gaps, counts['people'] - 1  # The colleague already on each of these sessions is excluded.


# Capture the actual click, excluding Playwright's scroll and actionability checks. A held answer is inert while busy.
# Only the final result has Show all, even when a provisional page already offers people who can take the place.
WATCH_CLICK = """assigning => {
  window.__clickTimes = {};
  addEventListener('click', () => {
    const start = performance.now(), times = window.__clickTimes;
    const frame = () => {
      const grid = document.querySelector('.wg-pbody:not([aria-busy=true])');
      if (assigning) {
        if (document.querySelector('.wg-done')?.checkVisibility()) times.confirmed = performance.now() - start;
      } else if (grid?.querySelector('button.wg-put:not(.warn):enabled')?.checkVisibility()) {
        times.usable ??= performance.now() - start;
        if (grid.querySelector('.wg-wait button')) times.final = performance.now() - start;
      }
      if (times.final == null && times.confirmed == null) requestAnimationFrame(frame);
    };
    requestAnimationFrame(frame);
  }, {capture:true, once:true});
}"""


def check_staffing_exclusions(h, w, selected):
    """Inspect completed worker answers outside the timed clicks. Keep only aggregate counts."""
    checked = set()
    with transaction(h.app.state.engine) as db:
        results = db.scalars(select(m.Job.result).where(m.Job.workspace_id == w['id'], m.Job.kind == 'fill_options',
                                                       m.Job.status == 'succeeded'))
        for result in results:
            if result['shift_id'] not in selected:
                continue
            blocked = [{f['code'] for f in c['findings'] if f['severity'] == 'error'}
                       for c in result['candidates'] if c['status'] == 'blocked']
            assert sum('UNAVAILABLE' in codes for codes in blocked) == 16
            assert sum('RESTRICTION' in codes for codes in blocked) == 4
            checked.add(result['shift_id'])
    assert checked == selected


def test_six_month_availability_and_assignment(browser, h, request, tmp_path, record_property):
    from .test_browser_autoschedule_liveness import DESKTOP, RealWorker
    from .test_draft_edit_scale import same_check, stored, whole_check

    w, open_places, candidate_count = six_month_rota(h, record_property)
    h.live_worker = True
    origin = request.getfixturevalue('live_server')
    context, page = sign_in(browser, origin, 'coordinator', DESKTOP, todays_look=False)
    worker = RealWorker(tmp_path, held=False)
    try:
        worker.until(page, 'worker ready', lambda: page.request.get(origin + '/health/service').ok)
        # Start with a fresh document so a worker probe from before startup cannot select the synchronous path.
        page.goto('about:blank')
        page.goto(f"{origin}/#schedule/week/{w['starts_on']}?edit={w['id']}&look=new")
        grid = page.locator('#schedule-view:not([data-reading]) .wk-grid')
        gaps = grid.locator('button.pchip.gap[data-shift]')
        expect(gaps.nth(1)).to_be_visible(timeout=PAGE_LOAD_MS)
        first, other = (gaps.nth(i).get_attribute('data-shift') for i in range(2))
        assert first != other and {first, other} <= open_places.keys()
        bench = page.locator('.wg-bench')
        asked = []
        page.on('response', lambda r: asked.append((r.request.post_data_json['shift_id'], r.status))
                if '/api/planner/fill-options' in r.url and r.request.method == 'POST' else None)
        for label, shift in [('first', first), ('repeat', first), ('different', other)]:
            page.evaluate(WATCH_CLICK, False)
            grid.locator(f'button.pchip.gap[data-shift="{shift}"]').click()
            all_people = bench.get_by_role('button', name=f'Show all {candidate_count}', exact=True)
            expect(all_people).to_be_visible(timeout=PAGE_LOAD_MS)
            times = page.wait_for_function('() => window.__clickTimes.final != null && window.__clickTimes',
                                           timeout=PAGE_LOAD_MS).json_value()
            for stage in ('usable', 'final'):
                record_property(f'{label}_{stage}_ms', times[stage])
            if shift == first:
                bench.get_by_role('button', name='Everyone', exact=True).click()
                expect(bench.locator('.wg-put')).to_have_count(0)
        assert (first, 202) in asked and (other, 202) in asked, asked

        check_staffing_exclusions(h, w, {first, other})

        put = bench.locator('button.wg-put:not(.warn)').first
        person = put.evaluate("b => b.closest('[data-bench-person]').dataset.benchPerson")
        page.evaluate(WATCH_CLICK, True)
        put.click()
        done = bench.locator('.wg-done')
        expect(done).to_contain_text('added to', timeout=PAGE_LOAD_MS)
        times = page.wait_for_function('() => window.__clickTimes.confirmed != null && window.__clickTimes',
                                       timeout=PAGE_LOAD_MS).json_value()
        record_property('assignment_confirmed_ms', times['confirmed'])
        expect(done).to_contain_text('Every place is filled', timeout=PAGE_LOAD_MS)
        assigned = drawn_duty(grid, other, person)
        expect(assigned).to_be_visible()
        reload_started = perf_counter()
        page.reload()
        expect(assigned).to_be_visible(timeout=PAGE_LOAD_MS)
        record_property('reload_ms', round((perf_counter() - reload_started) * 1000))
        expect(grid.locator(f'.pchip.gap[data-shift="{other}"]')).to_have_count(0)
        expect(grid.locator(f'.pchip.gap[data-shift="{first}"]')).to_be_visible()
        saved = next(s for s in h.detail(w)['shifts'] if s['id'] == other)
        assert sorted(p['person_id'] for p in saved['participants']) == sorted([open_places[other], person])
        assert same_check(stored(h, w), whole_check(h, w))
    finally:
        worker.kill()
        context.close()
