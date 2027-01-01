"""The new Rules page and the new Schedule's Day view within DESIGN.md's page budgets on a large department: the largest
part of the page is painted within 2.5 s of loading its address, and the first press is answered within 200 ms. Both are
the browser's own figures (largest-contentful-paint, event timing), taken five times; the middle one counts. There is no
allowance for a slow machine: the nightly report gives the machine's own speed beside a failure.

Golden clinics also report single-sample navigation and assignment times to visible DOM at three sizes.
These observations have no pass/fail time budget."""
import datetime as dt
import json
from statistics import median
from time import perf_counter

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.job_slots import CHECK_KINDS, INTERACTIVE_KINDS
from apps.api.settings import Settings
from apps.worker.main import heartbeat, process_one
from scripts.golden_department import day

from .browser_seed import storage_state
from .synthetic_departments import seed_synthetic
from .test_browser import PAGE_LOAD_MS, browser, live_server, loaded_page, new_context, open_app, reads_settled, sign_in, wait_until  # noqa: F401
from .test_browser_frontend_budget import department  # noqa: F401 -- a fixture
from .test_browser_rule_catalogue import flag
from .test_browser_schedule import checked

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
WATCH_DOM = """(selector, click = true, week = false) => {
  const now = () => new PerformanceMark('sample').startTime;
  window.sample = null;
  function watch(start) {
    let skeleton, attached, released;
    const observer = new MutationObserver(records => {
      if (week && !skeleton) {
        skeleton = document.querySelector('#main .page-sk.sk-calendar[aria-busy=true]');
        if (skeleton) attached = now();
      }
      if (skeleton && released == null && records.some(r =>
          r.target === skeleton && r.attributeName === 'aria-busy' && !skeleton.hasAttribute('aria-busy'))) {
        released = now();
      }
      const node = document.querySelector(selector);
      if (!node?.getClientRects().length || !node.checkVisibility({visibilityProperty: true})) return;
      observer.disconnect();
      window.sample = {start, end: now()};
      if (week) Object.assign(window.sample, {attached, released});
    });
    observer.observe(document, {subtree: true, childList: true,
      attributeFilter: ['data-loaded-view', 'data-reading', 'aria-busy', 'hidden']});
  }
  if (click) window.addEventListener('click', () => watch(now()), {once: true, capture: true});
  else {
    const entries = [];
    const resources = new PerformanceObserver(list => entries.push(...list.getEntries()));
    resources.observe({type: 'resource', buffered: true});
    // Keep pending entries for subsequent counts against the same visibility mark.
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
      const reply = window.timings().find(r => r.startTime >= window.sample.start &&
        new URL(r.name).pathname === '/api/commands');
      return {same: view === document.querySelector('#schedule-view'), total: cells.length,
              response_to_dom_ms: reply && Math.round((window.sample.end - reply.responseEnd) * 10) / 10,
              kept: cells.filter(c => c.isConnected).length};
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


def assign_twice(page, targets, record_property):
    saved = {}
    for index, shift in enumerate(targets, 1):
        watched_gap(page, shift).click()
        record_property(f'tray_{index}_ms', visible_ms(page, PUT))
        saved[shift], _, _ = put_first(page, shift, record_property, index)
        everyone = page.locator('.wg-bench').get_by_role('button', name='Everyone', exact=True)
        if everyone.is_visible():
            everyone.click()
    return saved


# Only aggregates leave the page. The gap after the observed responses can include other reads,
# offscreen work and settle(). Neither assembly, grid construction nor the added hold is observable.
WEEK_TIMINGS = """({draft, first, until}) => {
  const {start, end, attached, released} = window.sample;
  const path = '/api/workspaces/' + encodeURIComponent(draft);
  const reads = {list: [], compact: [], shifts: [], validation: [], published: []};
  const firstPages = new Set();
  for (const r of window.timings()) {
    if (r.initiatorType !== 'fetch' || !(start <= r.startTime && r.startTime <= r.responseEnd &&
        r.responseEnd > 0 && r.responseEnd <= end)) continue;
    const {origin, pathname, searchParams: q} = new URL(r.name);
    if (origin !== location.origin) continue;
    if (pathname === '/api/workspaces' && q.get('offset') === '0') reads.list.push(r.responseEnd);
    if (pathname === path && q.get('view') === 'compact') reads.compact.push(r.responseEnd);
    if (q.get('start') !== first || q.get('end') !== until) continue;
    if (pathname === '/api/schedule/sessions') reads.published.push(r.responseEnd);
    const part = q.get('part');
    if (pathname === path + '/parts' && (part === 'shifts' || part === 'validation')) {
      reads[part].push(r.responseEnd);
      if (q.get('offset') === '0') firstPages.add(part);
    }
  }
  const ms = n => Math.round(n * 10) / 10;
  const metrics = {};
  for (const [key, ends] of Object.entries(reads)) {
    metrics[key + '_count'] = ends.length;
    metrics[key + '_response_end_ms'] = ends.length ? ms(Math.max(...ends) - start) : null;
  }
  const groups = Object.values(reads);
  metrics.last_observed_read_to_grid_ms = firstPages.size === 2 && groups.every(g => g.length)
    ? ms(end - Math.max(...groups.flat())) : null;
  const mounted = Number.isFinite(attached) && start <= attached && attached <= end;
  metrics.skeleton_attached_ms = mounted ? ms(attached - start) : null;
  metrics.skeleton_released_ms = mounted && Number.isFinite(released) && attached <= released && released <= end
    ? ms(released - start) : null;
  metrics.assembly_ms = metrics.grid_build_ms = metrics.skeleton_added_delay_ms = null;
  return metrics;
}"""


# Observation only. Resource Timing cannot show revision acceptance, an unobserved tail
# or how much time starting a continuation earlier would save.
MONTH_TIMINGS = """({draft, first, until, pageSize}) => {
  const {start, end} = window.sample;
  const path = '/api/workspaces/' + encodeURIComponent(draft);
  const details = [], parts = {shifts: [], validation: []};
  const network = r => r.responseStatus === 200 && r.transferSize > 0 && r.encodedBodySize > 0 &&
    r.workerStart === 0 && !r.deliveryType && r.requestStart > 0 && r.startTime <= r.requestStart &&
    r.requestStart <= r.responseStart && r.responseStart <= r.responseEnd && r.responseEnd <= end;
  for (const r of window.timings()) {
    if (r.initiatorType !== 'fetch' || !(start <= r.startTime && r.startTime <= end)) continue;
    const {origin, pathname, searchParams: q} = new URL(r.name);
    if (origin !== location.origin) continue;
    if (pathname === path) details.push({q, r});
    if (pathname !== path + '/parts' || !q.getAll('start').includes(first) || !q.getAll('end').includes(until)) continue;
    for (const part of Object.keys(parts)) {
      if (q.getAll('part').includes(part)) parts[part].push({q, r});
    }
  }
  const compact = details.length === 1 && details[0].q.size === 1 &&
    details[0].q.get('view') === 'compact' && network(details[0].r) ? details[0].r : null;
  const metrics = {};
  for (const [part, rows] of Object.entries(parts)) {
    const gap = part + '_observed_gap_after_first_page_ms';
    const both = part + '_observed_gap_after_first_page_and_compact_ms';
    metrics[gap] = metrics[both] = null;
    // partPath sends only part, start, end and offset. Extra or repeated fields are ambiguous.
    if (!compact || rows.length < 2 || !rows.every(({q, r}) => q.size === 4 && network(r))) continue;
    // Require each canonical offset exactly once, including zero, regardless of completion order.
    const pages = new Map(rows.map(({q, r}) => [q.get('offset'), r]));
    if (rows.some((_, i) => !pages.has(String(i * pageSize)))) continue;
    const firstEnd = pages.get('0').responseEnd;
    pages.delete('0');
    const next = Math.min(...Array.from(pages.values(), r => r.startTime));
    const bothEnd = Math.max(firstEnd, compact.responseEnd);
    if (next < bothEnd) continue;
    metrics[gap] = Math.round((next - firstEnd) * 10) / 10;
    metrics[both] = Math.round((next - bothEnd) * 10) / 10;
  }
  return metrics;
}"""


def golden_clinic_with_week_start(h, size, record_property):
    flag(h, legacy=False)
    clinic = seed_synthetic(h, size, 'clinic', seed=0)
    draft = checked(h, clinic.receipt['workspace'])
    data = clinic.snapshot()
    sessions = clinic.sessions(data)
    assert len(sessions) == clinic.spec['session_count']
    record_property('sessions', len(sessions))
    return draft, sessions, data['organisation']['week_start']


def golden_clinic(h, size, record_property):
    draft, sessions, _ = golden_clinic_with_week_start(h, size, record_property)
    return draft, sessions


@pytest.mark.parametrize('size', ['s', 'm', 'l'])
def test_golden_clinic_routes_and_consecutive_saves(browser, live_server, h, record_property, size):  # noqa: F811
    """Fresh signed-in contexts (browser cold, server shared), then two edits in the same Week."""
    draft, sessions, week_start = golden_clinic_with_week_start(h, size, record_property)
    # Wednesday has two places so the next edit also exercises leaving the filtered People tray.
    targets = [sessions['clinic-0-mid', day(offset)]['id'] for offset in (2, 3)]
    auth = storage_state(live_server, h.client('coordinator').cookies, harness=h, role='coordinator')
    assert auth is not None
    grid = '#schedule-view:not([data-reading])'
    anchor = dt.date.fromisoformat(day(2))
    edit = f"{anchor}?edit={draft['id']}&look=new"
    routes = [
        ('month', f'schedule/month/{edit}', f'{grid} .wl-month .wl-line[data-session]'),
        ('people_days', f'schedule/people/{edit}', f'{grid} .people-grid [data-row-person]'),
        ('settings', 'configuration', '.setup-steps'),
        ('requests', 'requests', '.requests .dt-body[aria-busy=false]'),
        ('rules', 'rules?look=new', '.wr-item[data-rule]'),
        ('people', 'people', 'tbody tr[data-row]'),
        ('home', 'home', '.home-needs :is(.home-needs-list, .home-clear)'),
        ('week', f'schedule/week/{edit}', f'{grid} .wk-grid .pchip.gap[data-shift="{targets[0]}"]'),
    ]
    for name, route, content in routes:
        selector = f'#main[data-loaded-view="{loaded_page(route)}"] {content}'
        context = new_context(browser, storage_state=auth, todays_look=False)
        try:
            context.add_init_script(f'({WATCH_DOM})({json.dumps(selector)}, false, {json.dumps(name == "week")})')
            page = open_app(context, live_server, route)
            record_property(f'cold_{name}_ms', visible_ms(page, selector))
            scripts = page.evaluate("""() => window.timings().filter(r =>
              r.responseEnd <= window.sample.end && new URL(r.name).pathname.endsWith('.js')).length""")
            assert scripts > 0
            record_property(f'cold_{name}_scripts', scripts)
            expect(page.locator('#main [role=alert]')).to_have_count(0)
            if name == 'week':
                reads_settled(page)
                first = anchor - dt.timedelta(days=(anchor.weekday() - week_start) % 7)
                week = {'draft': draft['id'], 'first': first.isoformat(), 'until': (first + dt.timedelta(days=7)).isoformat()}
                for key, value in page.evaluate(WEEK_TIMINGS, week).items():
                    record_property(f'cold_week_{key}', value)
                saved = assign_twice(page, targets, record_property)
            elif name == 'month':
                from .test_browser_home import month_start

                month = {'draft': draft['id'], 'first': month_start(anchor).isoformat(),
                         'until': month_start(anchor, 1).isoformat(),
                         'pageSize': Settings.from_env().workspace_read_page_size}
                for key, value in page.evaluate(MONTH_TIMINGS, month).items():
                    record_property(f'cold_month_{key}', value)
        finally:
            context.close()
    actual = {s['id']: [p['person_id'] for p in s['participants']] for s in h.detail(draft)['shifts']}
    for shift in targets:
        assert actual[shift] == [saved[shift]]


def run_worker(engine, kinds, record_property, name):
    """One real claim through process_one return, including persistence and cleanup, excluding queue delay."""
    started = perf_counter()
    assert process_one(engine, kinds=kinds)
    record_property(name, round((perf_counter() - started) * 1000, 1))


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
    finally:
        context.close()
