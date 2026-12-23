"""Issue 422: a run whose worker stops says so (panel and footer strip), with Cancel as the safe way out, and says so no
more once the worker answers again; a run restarted after a lost worker says which attempt it is on. The job list and
the rota summary are the real API's, with the running job's marks and the worker's liveness written in by the test
(the server's side is tested in tests/test_job_search_control_record.py and the worker's own tests)."""
import re
from datetime import timedelta

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from apps.worker import main as worker_main
from packages.domain.time import now as clock_now
from .test_browser import auto_result, auto_setup, browser, live_server, navigate, open_rota, open_scheduling, reads_settled, route_fetch, sign_in, wait_held, wait_run_created  # noqa: F401
from .test_browser_cp_sat import _process_and_poll, cp_server  # noqa: F401
from .test_browser_autoschedule_live import Stream, rota

pytestmark = pytest.mark.browser
DESKTOP = {'width': 1440, 'height': 900}


class Worker:
    """The rota summary's worker liveness as the test sets it; counts the summary reads the page makes."""
    def __init__(self, page, origin, workspace_id):
        self.liveness = {'worker_liveness': 'running', 'worker_heartbeat_max_age_seconds': 60}
        self.reads = 0
        page.route(re.compile(re.escape(origin + '/api/workspaces/' + workspace_id + '/summary') + r'(\?.*)?$'), self.answer)

    def answer(self, route):
        self.reads += 1
        response = route_fetch(route)
        body = response.json()
        route.fulfill(response=response, json={**body, **self.liveness})


def running(browser, server, h):
    w, _ = rota(h, [(4, 8, []), (5, 8, [])], name='Liveness run')
    h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'}, revision=w['revision'])
    context, page = sign_in(browser, server, 'coordinator', viewport=DESKTOP)
    worker = Worker(page, server, w['id'])
    stream = Stream(page, server, w['id'])
    return context, page, stream, worker, w


def ago(seconds):
    return (clock_now() - timedelta(seconds=seconds)).isoformat()


def test_a_stopped_worker_is_said_with_cancel_and_cleared_when_it_answers_again(browser, cp_server, h):
    context, page, stream, worker, w = running(browser, cp_server, h)
    try:
        # Its last heartbeat ten minutes ago, against a 60 s limit.
        stream.extra = {'attempts': 1, 'started_at': ago(900), 'heartbeat_at': ago(600)}
        open_rota(page, w['id'])
        panel = page.locator('#auto-panel')
        expect(panel).to_be_visible()
        progress = panel.locator('.auto-progress')
        expect(progress).to_have_attribute('data-liveness', 'stalled')
        expect(progress).to_have_class(re.compile(r'\bis-stalled\b'))
        expect(panel.locator('.auto-liveness-badge')).to_have_text('Worker not responding')
        expect(panel.locator('.auto-liveness-note')).to_contain_text(
            re.compile(r'The scheduling worker stopped responding \(last update 10 min( \d+ s)? ago\)\. '
                       r'Cancelling leaves the draft unchanged'))
        expect(panel.get_by_role('button', name='Cancel auto-schedule', exact=True)).to_be_visible()
        # "You can keep working" is not said of a run nobody is working on, and no "up to … left" countdown.
        expect(panel.locator('.auto-keep-working')).to_have_count(0)
        expect(progress.locator('.auto-time')).not_to_contain_text('left')
        expect(progress.get_by_role('progressbar', name='Auto-schedule progress')).to_have_attribute(
            'aria-valuetext', re.compile(r', Worker not responding$'))
        strip = page.locator('.app-footer .asl-strip')
        expect(strip).to_have_class(re.compile(r'\bis-stalled\b'))
        expect(strip.locator('.asl-liveness')).to_contain_text('Worker not responding')

        # The worker beats again: the warning goes from the panel and the footer.
        stream.extra = {'attempts': 1, 'started_at': ago(900), 'heartbeat_at': clock_now().isoformat()}
        expect(progress).to_have_attribute('data-liveness', 'active', timeout=30_000)
        expect(panel.locator('.auto-liveness-badge')).to_have_count(0)
        expect(panel.locator('.auto-liveness-note')).to_have_count(0)
        expect(panel.locator('.auto-keep-working')).to_be_visible()
        expect(strip).not_to_have_class(re.compile(r'\bis-stalled\b'))
        expect(strip.locator('.asl-liveness')).to_be_hidden()
    finally:
        context.close()


def test_a_worker_the_summary_says_is_down_stalls_the_run_even_with_a_recent_heartbeat(browser, cp_server, h):
    context, page, stream, worker, w = running(browser, cp_server, h)
    try:
        worker.liveness = {'worker_liveness': 'not_responding', 'worker_heartbeat_max_age_seconds': 60}
        stream.extra = {'attempts': 1, 'started_at': ago(30), 'heartbeat_at': ago(5)}
        open_rota(page, w['id'])
        panel = page.locator('#auto-panel')
        expect(panel.locator('.auto-progress')).to_have_attribute('data-liveness', 'stalled')
        expect(panel.locator('.auto-liveness-badge')).to_have_text('Worker not responding')
        expect(panel.locator('.auto-head')).to_contain_text('worker not responding')
    finally:
        context.close()


def test_a_run_restarted_after_a_lost_worker_says_its_attempt(browser, cp_server, h):
    context, page, stream, worker, w = running(browser, cp_server, h)
    try:
        lost = {'attempts': 2, 'error_code': 'WORKER_LEASE_EXPIRED'}
        stream.extra = {**lost, 'started_at': ago(20), 'heartbeat_at': ago(2)}
        open_rota(page, w['id'])
        panel = page.locator('#auto-panel')
        progress = panel.locator('.auto-progress')
        expect(progress).to_have_attribute('data-liveness', 'active')
        expect(panel.locator('.auto-head')).to_contain_text('running · attempt 2')
        expect(progress.locator('.auto-liveness')).to_contain_text('Restarted · attempt 2')
        expect(progress.locator('.auto-liveness')).to_contain_text('Recovered after previous worker stopped responding')
        expect(page.locator('.app-footer .asl-strip .asl-liveness')).to_contain_text('Restarted · attempt 2')

        # Requeued again after its second worker was lost: waiting to restart as attempt 3, Cancel still safe.
        stream.extra = {**lost, 'status': 'queued', 'started_at': None, 'heartbeat_at': None, 'progress': None}
        expect(panel.locator('.auto-head')).to_contain_text('restarting · attempt 3', timeout=30_000)
        expect(panel.locator('.auto-liveness-note')).to_contain_text(
            'Previous attempt stopped responding. Queued to restart as attempt 3. Cancelling leaves the draft unchanged.')
        expect(panel.locator('.auto-stage')).to_contain_text('Waiting for the scheduler to restart')
        expect(panel.get_by_role('button', name='Cancel auto-schedule', exact=True)).to_be_visible()
    finally:
        context.close()


def test_a_healthy_run_reads_the_worker_summary_far_less_often_than_the_job(browser, cp_server, h):
    """The liveness read is throttled (20 s while healthy), not one rota summary per job poll."""
    context, page, stream, worker, w = running(browser, cp_server, h)
    try:
        stream.extra = {'attempts': 1, 'started_at': ago(5), 'heartbeat_at': ago(1)}
        open_rota(page, w['id'])
        expect(page.locator('#auto-panel .auto-progress')).to_have_attribute('data-liveness', 'active')
        before_jobs, before_summary = stream.reads, worker.reads
        stream.wait_reads(page, 8)
        assert stream.reads - before_jobs >= 8
        assert worker.reads - before_summary <= 2, (stream.reads - before_jobs, worker.reads - before_summary)
    finally:
        context.close()


def test_skewed_browser_clock_keeps_healthy_run_active_and_strip_status_clears_on_recovery(browser, cp_server, h):
    """A browser clock well ahead of the server does not falsely stall a live run, and strip status text clears on recovery."""
    context, page, stream, worker, w = running(browser, cp_server, h)
    try:
        # Browser wall clock already 10 min ahead of the server on initial load (without disturbing timers).
        page.clock.set_system_time(clock_now() + timedelta(minutes=10))
        stream.extra = {'attempts': 1, 'started_at': ago(5), 'heartbeat_at': ago(1)}
        open_rota(page, w['id'])
        panel = page.locator('#auto-panel')
        progress = panel.locator('.auto-progress')
        strip = page.locator('.app-footer .asl-strip')
        expect(progress).to_have_attribute('data-liveness', 'active')
        expect(strip.get_by_role('status')).to_have_text('Step 2 of 5: Preparing')

        # Shift the browser wall clock another 20 min ahead mid-run while the job keeps reporting a fresh server heartbeat.
        page.clock.set_system_time(clock_now() + timedelta(minutes=30))
        stream.extra = {'attempts': 1, 'started_at': ago(10), 'heartbeat_at': ago(1)}
        stream.wait_reads(page, 2)
        expect(progress).to_have_attribute('data-liveness', 'active')
        expect(panel.locator('.auto-liveness-badge')).to_have_count(0)
        expect(strip).not_to_have_class(re.compile(r'\bis-stalled\b'))
        expect(strip.get_by_role('status')).to_have_text('Step 2 of 5: Preparing')

        # A genuine stall surfaces in strip status, and recovery on the same step clears it back cleanly.
        stream.extra = {'attempts': 1, 'started_at': ago(900), 'heartbeat_at': ago(600)}
        expect(strip.get_by_role('status')).to_have_text('Step 2 of 5: Preparing. Worker not responding', timeout=30_000)
        stream.extra = {'attempts': 1, 'started_at': ago(900), 'heartbeat_at': clock_now().isoformat()}
        expect(strip.get_by_role('status')).to_have_text('Step 2 of 5: Preparing', timeout=30_000)
    finally:
        context.close()


# The tests above write the worker's state into the replies; these use the server's own: no worker has ever checked in,
# or a worker took the run and died (its claim stays, its heartbeat is older than the lease).
def generation_jobs(h, w):
    jobs = [j for j in h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'] if j['kind'] == 'generation']
    return sorted(jobs, key=lambda j: j['created_at'])


def open_and_run(browser, server, h, name):
    w, _ = rota(h, [(4, 8, []), (5, 8, [])], name=name)
    context, page = sign_in(browser, server, 'coordinator', viewport=DESKTOP)
    try:
        open_rota(page, w['id'])
        open_scheduling(page)
        panel = page.locator('#auto-panel')
        run_again(page, panel)
    except BaseException:
        context.close()
        raise
    return context, page, panel, w


def run_again(page, panel):
    panel.get_by_role('button', name='Run auto-schedule', exact=True).click()
    wait_run_created(page)


def panel_says(page, panel, label, detail):
    """The footer and the panel say it as soon as the worker's state is read, and still do after the panel's next poll
    (at most 30 s away, brought forward), which reads that state again."""
    footer = page.get_by_role('contentinfo')
    reads_settled(page)
    expect(footer).to_contain_text(label)
    expect(panel).to_contain_text(detail)
    page.clock.fast_forward(30_500)
    reads_settled(page)
    expect(footer).to_contain_text(label)
    expect(panel).to_contain_text(detail)


def lose_the_worker(h, job_id):
    """A worker claims the queued run and dies: nothing renews its lease, which is then past."""
    claim = worker_main.claim_pending(h.app.state.engine, kinds=('generation',))
    assert claim and claim['id'] == job_id
    with transaction(h.app.state.engine, write=True) as db:
        job = db.get(m.Job, job_id)
        job.started_at = job.heartbeat_at = m.now() - timedelta(seconds=worker_main.JOB_LEASE_SECONDS + 1)


def test_a_run_no_worker_takes_says_so_and_runs_again_after_cancel(browser, cp_server, h):
    context, page, panel, w = open_and_run(browser, cp_server, h, 'Waiting run')
    try:
        panel_says(page, panel, 'No worker running', 'No scheduling worker is running yet.')
        # The waiting run is the only one: neither the panel nor a reload offers or sends a second.
        expect(panel.get_by_role('button', name='Run auto-schedule', exact=True)).to_have_count(0)
        page.reload()
        panel_says(page, panel, 'No worker running', 'No scheduling worker is running yet.')
        waiting, = generation_jobs(h, w)
        assert waiting['status'] == 'queued'
        # Operations shows the same run waiting, with nothing to press. An operator may still cancel by contract
        # (PERMISSIONS['job.cancel']); an auditor may not, and neither may start a run.
        for role in ('operator', 'auditor'):
            other, operations = sign_in(browser, cp_server, role, viewport=DESKTOP, route='system/operations')
            try:
                main = operations.get_by_role('main')
                expect(main).to_contain_text('Never started')
                queue = main.locator('div').filter(has=operations.get_by_role('heading', name='Scheduling jobs', exact=True)).last
                expect(queue).to_contain_text(re.compile(r'1\s*queued'))
                expect(queue.get_by_role('button')).to_have_count(0)
                expect(main.get_by_role('button', name=re.compile('auto-schedule', re.I))).to_have_count(0)
            finally:
                other.close()
            h.command(role, 'job.create', {'workspace_id': w['id'], 'kind': 'generation'}, revision=w['revision'], status=403)

        h.command('auditor', 'job.cancel', {'reason': 'Not this role'}, waiting['id'], waiting['revision'], status=403)

        cancel = panel.get_by_role('button', name=re.compile('Cancel auto-schedule$'))
        cancel.click()
        cancel.click()  # the same button confirms
        run = panel.get_by_role('button', name='Run auto-schedule', exact=True)
        expect(run).to_be_enabled()
        run_again(page, panel)
        assert _process_and_poll(page, h)
        expect(panel.get_by_role('region', name='Review')).to_be_visible()
        assert [(j['id'] == waiting['id'], j['status']) for j in generation_jobs(h, w)] == [(True, 'cancelled'), (False, 'succeeded')]
    finally:
        context.close()


def test_the_panel_keeps_saying_no_worker_runs_while_it_asks_again(browser, cp_server, h):
    """Each later poll reads the worker's state again: until that read answers, the last answer stands in the panel and
    the footer, and the same answer again leaves both as they are."""
    context, page, panel, w = open_and_run(browser, cp_server, h, 'Asked again')
    footer = page.get_by_role('contentinfo')
    summary, held = re.compile(r'/api/workspaces/' + w['id'] + r'/summary(\?.*)?$'), []

    def says():
        expect(panel).to_contain_text('No scheduling worker is running yet.')
        expect(footer).to_contain_text('No worker running')
    try:
        reads_settled(page)
        says()
        page.route(summary, lambda route: held.append(route))
        for _ in range(3):
            page.clock.fast_forward(30_500)
            wait_held(page, held)  # the poll has read the job and drawn it; the worker's state is still on its way
            says()
            while held:
                held.pop().continue_()
            reads_settled(page)
            says()
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_the_panel_follows_a_worker_that_appears_and_keeps_no_answer_a_failed_read_left(browser, cp_server, h):
    context, page, panel, w = open_and_run(browser, cp_server, h, 'Worker appears')
    footer = page.get_by_role('contentinfo')
    try:
        reads_settled(page)
        expect(panel).to_contain_text('No scheduling worker is running yet.')
        worker = Worker(page, cp_server, w['id'])  # one checks in; the limit keeps the wait itself out of this
        worker.liveness = {'worker_liveness': 'running', 'worker_heartbeat_max_age_seconds': 3600}
        page.clock.fast_forward(30_500)
        expect(panel).to_contain_text('Queued. Cancelling leaves the draft unchanged.')
        expect(footer).not_to_contain_text('No worker running')

        reads_settled(page)
        worker.liveness = {'worker_liveness': 'never_seen', 'worker_heartbeat_max_age_seconds': 3600}
        page.clock.fast_forward(30_500)
        expect(panel).to_contain_text('No scheduling worker is running yet.')
        expect(footer).to_contain_text('No worker running')

        # The next read fails: what the worker did before is not said as if it were now.
        reads_settled(page)
        page.route(re.compile(r'/api/workspaces/' + w['id'] + r'/summary(\?.*)?$'), lambda route: route.abort())
        page.clock.fast_forward(30_500)
        expect(panel).to_contain_text('Queued. Cancelling leaves the draft unchanged.')
        expect(footer).not_to_contain_text('No worker running')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_a_run_whose_worker_died_restarts_as_the_same_job_and_a_lost_one_runs_again(browser, cp_server, h):
    context, page, panel, w = open_and_run(browser, cp_server, h, 'Worker lost')
    try:
        job, = generation_jobs(h, w)
        lose_the_worker(h, job['id'])
        page.reload()
        panel_says(page, panel, 'Worker not responding', 'The scheduling worker stopped responding')
        expect(panel.get_by_role('button', name='Run auto-schedule', exact=True)).to_have_count(0)
        # The next worker restarts the same job, and dies too; so does the third, the last attempt.
        for attempt in (2, 3):
            lose_the_worker(h, job['id'])
            page.reload()
            panel_says(page, panel, 'Worker not responding', f'Restarted · attempt {attempt}')
        assert [(j['id'], j['attempts']) for j in generation_jobs(h, w)] == [(job['id'], 3)]
        assert worker_main.claim_pending(h.app.state.engine, kinds=('generation',)) is None
        page.reload()
        open_scheduling(page)  # nothing is running, so the panel no longer opens by itself
        auto_result(panel)
        expect(panel).to_contain_text('Auto-schedule could not finish')
        lost, = generation_jobs(h, w)
        assert (lost['status'], lost['error_code']) == ('failed', 'WORKER_LEASE_EXPIRED')
        assert not any(s['participants'] for s in h.detail(w)['shifts'])

        auto_setup(panel)
        run_again(page, panel)
        assert _process_and_poll(page, h)
        expect(panel.get_by_role('region', name='Review')).to_be_visible()
        assert [(j['id'] == job['id'], j['status']) for j in generation_jobs(h, w)] == [(True, 'failed'), (False, 'succeeded')]
    finally:
        context.close()
