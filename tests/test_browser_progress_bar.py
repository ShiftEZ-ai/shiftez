"""The top progress bar (loading.ts track) is for waits the person started: opening a page whose content is not on
screen, an explicit Refresh or Retry, their own save. Background work (live refreshes, job polling, the automatic check,
the pulse) never shows it, so an idle Planner is still. Owner, 6 Nov 2026: "the line above moving from left to right
makes me anxious, like it is not loaded yet"."""
import json
import os
import re
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import record
from apps.worker.main import claim_job
from .test_be18_command_latency import edit, worker_up
from .test_browser import DRAFT_CHIP, browser, live_server, navigate, reads_settled, sign_in  # noqa: F401
from .test_browser_live_scopes import RECORD_PULSES
from .test_browser_published_currency import Other

pytestmark = pytest.mark.browser
DECEMBER = date(2026, 12, 6)  # a Sunday: a four-week December draft
# The bar's visible time, sampled every 100 ms (a lit sample counts 100 ms; a new lit run counts once).
BAR_CLOCK = """window.__bar={on:0,count:0,was:false};setInterval(()=>{const b=document.querySelector('.top-progress'),
  lit=!!b&&b.classList.contains('on')&&getComputedStyle(b).visibility!=='hidden';if(lit){window.__bar.on+=100;if(!window.__bar.was)window.__bar.count++;}
  window.__bar.was=lit;},100);"""
BAR_ON = "() => window.__bar.on"


def december_at_scale(h):
    """150 people and a four-week December draft of 500 sessions, checked (the department's shape)."""
    w = h.workspace('December at scale', DECEMBER.isoformat(), (DECEMBER + timedelta(days=28)).isoformat())
    dep, org = h.seed['department_id'], h.seed['organisation_id']
    with transaction(h.app.state.engine, write=True) as db:
        people = [{'id': str(uuid.uuid4()), 'organisation_id': org, 'display_name': f'Scale Person {k:03}', 'short_code': f'S{k:03}'}
                  for k in range(150)]
        db.execute(m.Person.__table__.insert(), people)
        pids = [p['id'] for p in people]
        db.execute(m.Membership.__table__.insert(), [{'id': m.uid(), 'department_id': dep, 'person_id': pid, 'category_id': h.seed['category'],
                                                      'starts_on': date(2024, 1, 1), 'ends_on': None} for pid in pids])
        db.execute(m.Eligibility.__table__.insert(), [{'id': m.uid(), 'department_id': dep, 'person_id': pid, 'service_id': sv,
                                                       'starts_on': date(2024, 1, 1)} for pid in pids for sv in h.seed['services']])
        snapshot = record(db.get(m.AssignmentType, h.seed['type']))
        shifts, assignments = [], []
        for n in range(500):
            at = datetime.combine(DECEMBER + timedelta(days=n % 28), datetime.min.time(), timezone.utc) + timedelta(hours=2 * ((n // 28) // 2))
            sid = m.uid()
            shifts.append({'id': sid, 'workspace_id': w['id'], 'assignment_type_id': h.seed['type'], 'type_revision': snapshot['revision'],
                           'type_snapshot': snapshot, 'location_id': h.seed['locations'][(n // 28) % 2], 'start': at, 'end': at + timedelta(hours=2)})
            assignments.append({'id': m.uid(), 'shift_id': sid, 'person_id': pids[n % 150], 'start': at, 'end': at + timedelta(hours=2)})
        db.execute(m.Shift.__table__.insert(), shifts)
        db.execute(m.ShiftService.__table__.insert(), [{'shift_id': s['id'], 'service_id': h.seed['services'][0]} for s in shifts])
        db.execute(m.Assignment.__table__.insert(), assignments)
    w = h.get('coordinator', '/api/workspaces/' + w['id'])['workspace']
    return h.lifecycle(w, 'validate')['workspace']


def running_check(h, w):
    """An assignment edit queues the complete check. Claim it, leaving its real status and stream available."""
    worker_up(h)
    reply = edit(h, w, h.detail(w)['shifts'][0], [])
    with transaction(h.app.state.engine, write=True) as db:
        job = claim_job(db, kinds=('validation',))
    assert job and job['id'] == reply['delta']['validation_job_id']
    return job['id']


def idle_planner_bar_ms(page, h, w, colleague, seconds):
    """Measure only idle time, including real job polls and live edits of a different rota every five seconds."""
    other = h.workspace("Someone else's rota", '2027-02-07', '2027-02-14')
    job_id = running_check(h, w)
    page.evaluate(RECORD_PULSES)
    with page.expect_response(lambda r: r.request.resource_type == 'eventsource' and f'job_id={job_id}' in r.url) as stream:
        navigate(page, f"schedule/week/{DECEMBER.isoformat()}?edit={w['id']}")
    assert stream.value.ok, stream.value.status
    expect(page.locator(f'#schedule-view {DRAFT_CHIP}').first).to_be_visible(timeout=60_000)
    # A visible chip and an unlit bar can still be inside the opening reads' 300 ms delay.
    # Finish those reads first, then let any visible opening bar finish its minimum display.
    reads_settled(page)
    expect(page.locator('.top-progress')).not_to_have_class(re.compile(r'\bon\b'), timeout=30_000)
    replies = set()
    page.on('response', lambda r: replies.add(r.url) if r.ok else None)
    page.evaluate(BAR_CLOCK)
    started = page.evaluate('performance.now()')
    # Keep the original observation period and cadence inclusive of the live command's own latency.
    for n in range(seconds // 5):
        # Only writes through the live server push changes to this SQLite browser session.
        start, end = f'2027-02-07T{8 + n % 8:02}:00:00+02:00', f'2027-02-07T{9 + n % 8:02}:00:00+02:00'
        other = colleague.command('shift.create', {
            'workspace_id': other['id'], 'assignment_type_id': h.seed['type'], 'location_id': h.seed['locations'][0],
            'service_ids': [h.seed['services'][0]], 'start': start, 'end': end,
            'participants': [{'person_id': h.seed['people'][0], 'start': start, 'end': end}],
            'override_reason': 'Synthetic live edit',
        }, revision=other['revision'])['workspace']
        page.wait_for_function('t => performance.now() >= t', arg=started + (n + 1) * 5000, timeout=30_000)
    assert any(url.endswith(f'/api/jobs/{job_id}/status') for url in replies), 'no successful idle check poll'
    assert page.evaluate("""id => window.livePulses.some(p => (p.changes || []).some(
        c => c.scope === 'workspace' && c.id === id))""", other['id']), 'no live edit of the other rota'
    assert any('/api/workspaces?' in url for url in replies), 'the rota list never refreshed'
    return round(page.evaluate(BAR_ON)), page.evaluate('window.__bar.count')


@pytest.fixture
def colleague(browser, live_server):
    planner = Other(browser, live_server, 'coordinator')
    try:
        yield planner
    finally:
        planner.context.close()


@pytest.mark.wall_benchmark
@pytest.mark.both_looks
def test_measure_idle_planner_bar_seconds_per_minute(browser, live_server, h, colleague, record_property):
    """The owner's measure (not a gate): seconds per minute the bar is on while the December Planner is idle.
    PW_API_DELAY_MS reproduces a loaded server (dev: reads of 0.3–2.4 s)."""
    w = december_at_scale(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        on, lit = idle_planner_bar_ms(page, h, w, colleague, 60)
        result = {'bar_on_seconds_per_minute': round(on / 1000, 1), 'times_lit': lit, 'api_delay_ms': os.getenv('PW_API_DELAY_MS', '0')}
        print('IDLE-BAR', json.dumps(result))
        record_property('bar_on_seconds', result['bar_on_seconds_per_minute'])
        if os.getenv('BAR_MEASUREMENT'):
            open(os.environ['BAR_MEASUREMENT'], 'w').write(json.dumps(result))
    finally:
        context.close()


@pytest.fixture
def slow_api(monkeypatch):
    """API answers take up to 600 ms, spanning the bar's 300 ms delay."""
    monkeypatch.setenv('PW_API_DELAY_MS', '600')


def test_an_idle_planner_never_shows_the_bar(browser, slow_api, live_server, h, colleague):
    """A December draft open and idle for 20 s while someone else changes another rota (live updates read quietly) and
    the automatic check's job is polled, with slow API replies: the bar never lights."""
    w = december_at_scale(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        on, lit = idle_planner_bar_ms(page, h, w, colleague, 20)
        assert (on, lit) == (0, 0), (on, lit)
        # The data stayed on screen throughout: no page skeleton replaced it.
        expect(page.locator('#main .loading.page-sk')).to_have_count(0)
    finally:
        context.close()


def without_kept_replies(page):
    """The person's own save: replies this tab holds are no longer shown as current (api.ts keptReads, keptEpoch), so the
    next page opened reads again. Without it, opening a page answers from the replies Home read, asks nothing and has
    nothing to wait for (c6d9edec1)."""
    lit = re.compile(r'\bon\b')
    with page.expect_response(lambda r: r.url.endswith('/api/commands')) as saved:
        page.evaluate("window.importBundle('api.js').then(m => m.command('table_view.create', {table_key: 'people', name: 'Read again', definition: {}}))")
    assert saved.value.ok, saved.value.text()
    expect(page.locator('.top-progress')).not_to_have_class(lit)


def held_command(page, held, script):
    """Sends a command from the page with /api/commands held; returns once the request is out."""
    with page.expect_request(lambda r: r.url.endswith('/api/commands'), timeout=15_000):
        # Not returned: page.evaluate would wait on the held command's promise until it gave up, and the bar is off by then.
        page.evaluate(f"() => {{ {script}; }}")


def release(held):
    for route in held:
        route.continue_()
    held.clear()


def past_the_delay(page):
    """Waits until well past the bar's 300 ms delay (the property measured is that nothing lit meanwhile)."""
    page.wait_for_function('t => performance.now() - t > 1000', arg=page.evaluate('performance.now()'))


@pytest.mark.parametrize('scheme', ['light', 'dark'])
def test_opening_a_page_and_a_save_show_the_bar_and_an_automatic_command_never(browser, live_server, h, scheme):
    """The waits the person started still show it (the 300 ms delay itself: test_browser_loading): opening a page and
    their own save. A command the app sends by itself (the automatic rota check) does not, however long it takes."""
    context, page = sign_in(browser, live_server, 'coordinator', color_scheme=scheme)
    bar = page.locator('.top-progress')
    lit = re.compile(r'\bon\b')
    held = []
    try:
        navigate(page, 'home')
        expect(page.locator('#main .loading')).to_have_count(0)
        without_kept_replies(page)
        # Opening the Schedule with its rota list held (a page read its opening waits for).
        page.route('**/api/workspaces?limit=*', lambda route: held.append(route))
        page.evaluate("location.hash = '#schedule'")
        expect(bar).to_have_class(lit)
        release(held)  # continue first: removing the last interceptor resumes held routes (Playwright 1.63+, test_browser.Held)
        page.unroute('**/api/workspaces?limit=*')
        expect(bar).not_to_have_class(lit)
        page.route('**/api/commands', lambda route: held.append(route))
        # The app's own check (a validation job), held: the bar stays off.
        held_command(page, held, "window.importBundle('api.js').then(m => m.command('job.create', {workspace_id: 'w', kind: 'validation', automatic: true}).catch(() => {}))")
        past_the_delay(page)
        expect(bar).not_to_have_class(lit)
        release(held)
        # The person's own save, held: the bar lights.
        held_command(page, held, "window.importBundle('api.js').then(m => m.command('table_view.create', {table_key: 'people', name: 'Mine', definition: {}}).catch(() => {}))")
        expect(bar).to_have_class(lit)
        release(held)
        expect(bar).not_to_have_class(lit)
    finally:
        context.close()


def test_with_reduced_motion_the_bar_does_not_move(browser, live_server, h):
    """Reduced motion: the bar shows as a still line, with no animation."""
    context, page = sign_in(browser, live_server, 'coordinator', reduced_motion='reduce')
    bar = page.locator('.top-progress')
    held = []
    try:
        navigate(page, 'home')
        page.route('**/api/commands', lambda route: held.append(route))
        held_command(page, held, "window.importBundle('api.js').then(m => m.command('table_view.create', {table_key: 'people', name: 'Still', definition: {}}).catch(() => {}))")
        expect(bar).to_have_class(re.compile(r'\bon\b'))
        assert bar.evaluate("b => getComputedStyle(b, '::after').animationName") == 'none'
        release(held)
    finally:
        context.close()
