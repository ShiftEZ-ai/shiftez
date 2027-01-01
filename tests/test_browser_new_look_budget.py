"""The new Rules page and the new Schedule's Day view within DESIGN.md's page budgets on a large department: the largest
part of the page is painted within 2.5 s of loading its address, and the first press is answered within 200 ms. Both are
the browser's own figures (largest-contentful-paint, event timing), taken five times; the middle one counts. There is no
allowance for a slow machine: the nightly report gives the machine's own speed beside a failure.

Golden clinics also report single-sample navigation and assignment times to visible DOM at three sizes.
These observations have no pass/fail time budget."""
import json
from statistics import median
from time import perf_counter

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.job_slots import CHECK_KINDS, INTERACTIVE_KINDS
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
    """Fresh signed-in contexts (browser cold, server shared), then two edits in the same Week."""
    draft, sessions = golden_clinic(h, size, record_property)
    # Wednesday has two places so the next edit also exercises leaving the filtered People tray.
    targets = [sessions['clinic-0-mid', day(offset)]['id'] for offset in (2, 3)]
    auth = storage_state(live_server, h.client('coordinator').cookies, harness=h, role='coordinator')
    assert auth is not None
    grid = '#schedule-view:not([data-reading])'
    edit = f"{day(2)}?edit={draft['id']}&look=new"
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
            context.add_init_script(f'({WATCH_DOM})({json.dumps(selector)}, false)')
            page = open_app(context, live_server, route)
            record_property(f'cold_{name}_ms', visible_ms(page, selector))
            scripts = page.evaluate("""() => window.timings().filter(r =>
              r.responseEnd <= window.sample.end && new URL(r.name).pathname.endsWith('.js')).length""")
            assert scripts > 0
            record_property(f'cold_{name}_scripts', scripts)
            expect(page.locator('#main [role=alert]')).to_have_count(0)
            if name == 'week':
                reads_settled(page)
                saved = assign_twice(page, targets, record_property)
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
