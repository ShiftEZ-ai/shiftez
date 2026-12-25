"""Issues 422 and 4259: a run whose worker stops says so (panel and footer strip), with Cancel as the safe way out, and says
so no more once the worker answers again; a run restarted after a lost worker says which attempt it is on. The job list and
the rota summary are the real API's, with the running job's marks and the worker's liveness written in by the test
(the server's side is tested in tests/test_job_search_control_record.py and the worker's own tests)."""
import os
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from apps.worker import main as worker_main
from packages.contracts.schemas import job_stop
from packages.domain.time import now as clock_now
from .test_browser import auto_result, auto_setup, browser, live_server, navigate, open_rota, open_scheduling, reads_settled, route_fetch, sign_in, wait_held, wait_run_created, wait_until  # noqa: F401
from .test_browser_cp_sat import _process_and_poll, cp_server  # noqa: F401
from .test_browser_autoschedule_live import Stream, rota

pytestmark = pytest.mark.browser
DESKTOP = {'width': 1440, 'height': 900}
STATUS = re.compile(r'/api/jobs/[^/?]+/status(\?.*)?$')
SILENT = ('No sign of life from the scheduler for over a minute. If it has stopped, the run is taken up again, or you see here '
          'how it ended.')
LAST_ATTEMPT = ('No sign of life from the scheduler for over a minute. If it has stopped, this was the run’s last attempt, so it is '
                'not started again.')
WAITS = 'The run was interrupted and waits for the scheduler to take it up again.'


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


def running(browser, server, h, viewport=DESKTOP):
    w, _ = rota(h, [(4, 8, []), (5, 8, [])], name='Liveness run')
    h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'}, revision=w['revision'])
    context, page = sign_in(browser, server, 'coordinator', viewport=viewport)
    worker = Worker(page, server, w['id'])
    stream = Stream(page, server, w['id'])
    return context, page, stream, worker, w


def answers(page, seconds):
    """So much time on the page's clock, with a status answer from the server every 6 s of it."""
    for _ in range(-(-seconds // 6)):
        reads_settled(page)
        with page.expect_response(STATUS):
            page.clock.fast_forward(6_000)
    reads_settled(page)


def silence_said(page, panel):
    """Answers go on until the panel says that there is no sign of life. (An answer over 10 s after the last one, on a busy machine,
    starts the 90 s again.)"""
    for _ in range(10):
        answers(page, 30)
        if panel.locator('.auto-progress').get_attribute('data-liveness') == 'stalled':
            return
    raise AssertionError('the panel never said that there is no sign of life')


def ago(seconds):
    return (clock_now() - timedelta(seconds=seconds)).isoformat()


def test_a_stopped_worker_is_said_with_cancel_and_cleared_when_it_answers_again(browser, cp_server, h):
    context, page, stream, worker, w = running(browser, cp_server, h)
    try:
        silent = {'attempts': 1, 'started_at': ago(900), 'heartbeat_at': ago(600), 'worker_seen_at': ago(600), 'last_attempt': False}
        stream.extra = silent
        open_rota(page, w['id'])
        panel = page.locator('#auto-panel')
        expect(panel).to_be_visible()
        progress, strip = panel.locator('.auto-progress'), page.locator('.app-footer .asl-strip')
        # The old times alone say nothing: they are another machine's clock.
        answers(page, 60)
        expect(progress).to_have_attribute('data-liveness', 'active')
        expect(strip.locator('.asl-liveness')).to_be_hidden()
        # The page slept for ten minutes: the first answer after that starts the 90 s again.
        page.clock.fast_forward(600_000)
        answers(page, 60)
        expect(progress).to_have_attribute('data-liveness', 'active')
        silence_said(page, panel)
        expect(progress).to_have_class(re.compile(r'\bis-stalled\b'))
        expect(panel.locator('.auto-liveness-badge')).to_have_text('No sign of life')
        expect(panel.locator('.auto-liveness-note')).to_contain_text(SILENT + ' Cancelling leaves the draft unchanged.')
        expect(panel.locator('.auto-head')).to_contain_text('no sign of life')
        expect(panel).not_to_contain_text('not responding')
        expect(panel.get_by_role('button', name='Cancel auto-schedule', exact=True)).to_be_visible()
        # "You can keep working" is not said of a run nobody is working on, and no "up to … left" countdown.
        expect(panel.locator('.auto-keep-working')).to_have_count(0)
        expect(progress.locator('.auto-time')).not_to_contain_text('left')
        expect(progress.get_by_role('progressbar', name='Auto-schedule progress')).to_have_attribute(
            'aria-valuetext', re.compile(r', No sign of life$'))
        expect(strip).to_have_class(re.compile(r'\bis-stalled\b'))
        expect(strip.locator('.asl-liveness')).to_contain_text('No sign of life')
        expect(strip.get_by_role('status')).to_have_text('Step 2 of 5: Preparing. ' + SILENT)
        expect(page.get_by_role('status').filter(has_text='No sign of life')).to_have_count(1)  # heard whole, and once

        # Unchanged answers draw nothing again: the panel keeps its very elements.
        stream.extra = {**silent, 'started_at': silent['started_at']}
        progress.evaluate("n=>{n.dataset.kept='1'}")
        answers(page, 9)
        expect(progress).to_have_attribute('data-kept', '1')

        # One sign changes: the warning goes from the panel and the footer by itself.
        stream.extra = {**silent, 'worker_seen_at': ago(590)}
        answers(page, 3)
        expect(progress).to_have_attribute('data-liveness', 'active')
        expect(panel.locator('.auto-liveness-badge')).to_have_count(0)
        expect(panel.locator('.auto-liveness-note')).to_have_count(0)
        expect(panel.locator('.auto-keep-working')).to_be_visible()
        expect(strip).not_to_have_class(re.compile(r'\bis-stalled\b'))
        expect(strip.locator('.asl-liveness')).to_be_hidden()
        expect(strip.get_by_role('status')).to_have_text('Step 2 of 5: Preparing')
    finally:
        context.close()


@pytest.mark.parametrize('viewport', [None, {'width': 390, 'height': 844}], ids=['desktop', 'phone'])
def test_a_run_that_waits_for_its_recovery_says_what_is_saved_and_the_next_try(browser, cp_server, h, viewport):
    """Instead of "No sign of life", and at once: the server knows it (issue 4389)."""
    context, page, stream, worker, w = running(browser, cp_server, h, *([viewport] if viewport else []))
    try:
        signs = {'attempts': 1, 'started_at': ago(900), 'heartbeat_at': ago(700), 'worker_seen_at': ago(700), 'last_attempt': False}
        stream.extra = {**signs, 'recovery_wait': {'next_try_at': ago(-600), 'schedule_saved': True}}
        open_rota(page, w['id'])
        answers(page, 6)
        panel = page.locator('#auto-panel')
        note = panel.locator('.auto-liveness-note')
        expect(note).to_contain_text(re.compile(
            r'Your schedule is saved but not finished yet\. Next try about \d\d:\d\d\. You can wait, or cancel and run again\.'))
        expect(panel.locator('.auto-liveness-badge')).to_have_text('Waits for its next try')
        expect(panel).not_to_contain_text('For over a minute')  # that is the time without a sign
        expect(panel.get_by_role('button', name='Cancel auto-schedule', exact=True)).to_be_visible()
        heard = page.get_by_role('status').filter(has_text='Your schedule is saved but not finished yet. It is tried again.')
        expect(heard).to_have_count(1)  # heard whole, and once
        expect(page.get_by_text('No sign of life')).to_have_count(0)
        assert page.evaluate('document.documentElement.scrollWidth<=document.documentElement.clientWidth')
        stream.extra = {**signs, 'recovery_wait': {'next_try_at': ago(5), 'schedule_saved': True}}
        answers(page, 6)
        expect(note).to_contain_text('Next try soon.')
        stream.extra = {**signs, 'heartbeat_at': ago(0), 'worker_seen_at': ago(0), 'attempts': 2}
        answers(page, 6)
        expect(note).to_have_count(0)
        expect(heard).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('width', [1280, 390])
def test_operations_names_the_jobs_that_wait_for_their_recovery(browser, cp_server, h, width):
    """A short line for each, the rest once it is opened. An auditor reads the number."""
    w = h.workspace('Waiting for recovery')
    entry = {'attempt': 1, 'tries': 3, 'cause': 'no_answer', 'code': 'DATABASE_UNAVAILABLE', 'since': ago(1500), 'next_try_at': ago(-600)}
    with transaction(h.app.state.engine, write=True) as db:
        row = m.Job(department_id=h.seed['department_id'], kind='generation', workspace_id=w['id'], status='running', attempts=1,
                    requested_by=h.seed['identities']['coordinator'], input_fingerprint='f' * 64, input_snapshot={},
                    started_at=clock_now() - timedelta(seconds=1600), heartbeat_at=clock_now() - timedelta(seconds=1500))
        db.add(row)
        db.flush()
        row.read_metadata = {**row.read_metadata, 'recovery_wait': entry}
        job_id = row.id
    context, page = sign_in(browser, cp_server, 'operator', viewport={'width': width, 'height': 844}, route='system/operations')
    try:
        waiting = page.get_by_role('main').get_by_role('button', name=re.compile(r'1\s*waiting for recovery'))
        waiting.click()
        dialog = page.get_by_role('dialog', name='Jobs waiting for recovery')
        line = dialog.locator('summary')
        expect(line).to_have_text(re.compile(r'^Auto-schedule · 3 tries · next about \d\d:\d\d$'))
        expect(dialog.get_by_text('The database did not answer in time')).to_be_hidden()
        line.click()
        expect(dialog.get_by_text('The database did not answer in time')).to_be_visible()
        expect(dialog.get_by_text(job_id)).to_be_visible()
        expect(dialog.get_by_text('DATABASE_UNAVAILABLE')).to_be_visible()
        expect(dialog.get_by_role('button', name='Run details')).to_have_count(0)  # an operator may not read the run
        assert page.evaluate('document.documentElement.scrollWidth<=document.documentElement.clientWidth')
        assert dialog.evaluate('n=>n.scrollWidth<=n.clientWidth')
    finally:
        context.close()
    context, page = sign_in(browser, cp_server, 'auditor', viewport={'width': width, 'height': 844}, route='system/operations')
    try:
        main = page.get_by_role('main')
        expect(main.get_by_text('waiting for recovery')).to_be_visible()
        expect(main.get_by_role('button', name=re.compile('waiting for recovery'))).to_have_count(0)
    finally:
        context.close()


def test_a_phone_hears_the_whole_message_once(browser, cp_server, h):
    context, page, stream, _, w = running(browser, cp_server, h, {'width': 390, 'height': 844})
    try:
        stream.extra = {'attempts': 3, 'started_at': ago(5), 'heartbeat_at': ago(5), 'worker_seen_at': ago(5), 'last_attempt': True}
        open_rota(page, w['id'])
        panel = page.locator('#auto-panel')
        expect(panel).to_be_visible()
        silence_said(page, panel)
        expect(panel.locator('.auto-liveness-note')).to_contain_text(LAST_ATTEMPT)
        heard = page.get_by_role('status').filter(has_text='No sign of life')
        expect(heard).to_have_count(1)
        expect(heard).to_contain_text(LAST_ATTEMPT[:-1])
    finally:
        context.close()


def test_a_running_run_is_not_judged_by_the_summarys_worker(browser, cp_server, h):
    """The summary knows any worker, by the server's clock; the run's own answers say whether its worker reports."""
    context, page, stream, worker, w = running(browser, cp_server, h)
    try:
        worker.liveness = {'worker_liveness': 'not_responding', 'worker_heartbeat_max_age_seconds': 60}
        stream.extra = {'attempts': 1, 'started_at': ago(30), 'heartbeat_at': ago(5), 'worker_seen_at': ago(5), 'last_attempt': False}
        open_rota(page, w['id'])
        panel = page.locator('#auto-panel')
        answers(page, 9)
        assert worker.reads
        expect(panel.locator('.auto-progress')).to_have_attribute('data-liveness', 'active')
        expect(panel).not_to_contain_text('not responding')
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
            WAITS + ' Cancelling leaves the draft unchanged.')
        expect(panel.locator('.auto-liveness')).to_contain_text('Queued for attempt 3')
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


def test_skewed_browser_clock_keeps_healthy_run_active(browser, cp_server, h):
    """A browser clock well ahead of the server does not falsely stall a live run."""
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
        footer = page.get_by_role('contentinfo')
        silence_said(page, panel)
        expect(footer).to_contain_text('No sign of life')
        expect(panel).to_contain_text(SILENT)
        expect(panel.get_by_role('button', name='Run auto-schedule', exact=True)).to_have_count(0)
        # The next worker restarts the same job, and dies too; so does the third, the last attempt.
        lose_the_worker(h, job['id'])
        lose_the_worker(h, job['id'])
        answers(page, 3)
        expect(panel).not_to_contain_text(re.compile('no sign of life', re.I))
        expect(panel).to_contain_text('Restarted · attempt 3')
        silence_said(page, panel)
        expect(footer).to_contain_text('No sign of life')
        expect(panel).to_contain_text(LAST_ATTEMPT)
        expect(panel).not_to_contain_text('taken up again')
        assert [(j['id'], j['attempts']) for j in generation_jobs(h, w)] == [(job['id'], 3)]
        assert worker_main.claim_pending(h.app.state.engine, kinds=('generation',)) is None
        page.reload()
        open_scheduling(page)  # nothing is running, so the panel no longer opens by itself
        auto_result(panel)
        expect(panel).to_contain_text(job_stop('generation', 'WORKER_ATTEMPTS_USED')['message'])
        expect(panel).not_to_contain_text('Recovered after')
        lost, = generation_jobs(h, w)
        assert (lost['status'], lost['error_code']) == ('failed', 'WORKER_ATTEMPTS_USED')
        assert not any(s['participants'] for s in h.detail(w)['shifts'])

        auto_setup(panel)
        run_again(page, panel)
        assert _process_and_poll(page, h)
        expect(panel.get_by_role('region', name='Review')).to_be_visible()
        assert [(j['id'] == job['id'], j['status']) for j in generation_jobs(h, w)] == [(True, 'failed'), (False, 'succeeded')]
    finally:
        context.close()


class RealWorker:
    """The deployed worker in a process of its own, as a container runs it: started again it has the same name. `held`: it
    reports on the run as always, but its solver never ends, so the test can stop it in the middle."""
    ENTRY = """
import sys, threading
from packages.domain.time import pin_clock

mode = sys.argv.pop()
pin_clock(sys.argv.pop())
from packages.domain import cp_sat
from apps.worker.main import main

def held(*args, progress=None, **kwargs):
    progress({'stage': 'summarizing', 'elapsed_seconds': 1})
    threading.Event().wait()

if mode == 'held':
    cp_sat.generate = held
main()
"""

    def __init__(self, tmp_path, held):
        self.log = open(tmp_path / f'worker-{held}.log', 'w', encoding='utf-8')
        env = {**os.environ, 'ROTA_SOLVER_WORKERS': '1', 'ROTA_WORKER_ID': 'synthetic-worker',
               'ROTA_WORKER_ALIVE_FILE': str(tmp_path / 'worker.alive')}
        self.process = subprocess.Popen([sys.executable, '-c', self.ENTRY, clock_now().isoformat(), 'held' if held else ''],
                                        env=env, cwd=Path(__file__).resolve().parents[1], stdout=self.log, stderr=self.log)

    def kill(self):
        """As the system does it when memory runs out: no word, no clean-up."""
        self.process.kill()
        self.process.wait()
        self.log.close()
        return self.said()

    def said(self):
        return Path(self.log.name).read_text(encoding='utf-8')

    def until(self, page, what, ready):
        """Waits for `ready`; a worker that ended by itself ends the wait."""
        failure = lambda: f'{what}: {self.said()[-3000:]}'
        wait_until(page, lambda: self.process.poll() is not None or ready(), failure, 90)
        assert ready(), failure()


def test_a_real_worker_killed_in_the_middle_is_said_and_the_run_then_finishes(browser, cp_server, h, tmp_path):
    context, page, panel, w = open_and_run(browser, cp_server, h, 'Killed worker')
    worker = RealWorker(tmp_path, held=True)
    try:
        def stage():
            job, = generation_jobs(h, w)
            return (job['progress'] or {}).get('stage') if job['status'] == 'running' else None
        worker.until(page, 'the worker runs the job', lambda: stage() == 'summarizing')
        page.clock.fast_forward(30_500)  # a queued run is asked for at most every 30 s
        expect(panel.locator('.auto-progress')).to_have_attribute('data-liveness', 'active')
        answers(page, 120)  # it lives and only takes long: nothing is said
        expect(panel.locator('.auto-progress')).to_have_attribute('data-liveness', 'active')
        expect(panel).not_to_contain_text(re.compile('no sign of life', re.I))

        worker.kill()
        silence_said(page, panel)
        expect(panel).to_contain_text(SILENT)
        expect(page.get_by_role('contentinfo')).to_contain_text('No sign of life')
        assert stage() == 'summarizing'

        worker = RealWorker(tmp_path, held=False)
        worker.until(page, 'the run is finished', lambda: generation_jobs(h, w)[0]['status'] == 'succeeded')
        page.clock.fast_forward(30_500)
        expect(panel.get_by_role('region', name='Review')).to_be_visible()
        expect(panel).not_to_contain_text(re.compile('no sign of life', re.I))
        job, = generation_jobs(h, w)
        assert job['attempts'] == 2
        lost, = [line for line in worker.kill().splitlines() if 'job_worker_lost' in line]
        assert job['id'] in lost and 'summarizing' in lost and 'synthetic-worker' in lost
    finally:
        if worker.process.poll() is None:
            worker.kill()
        context.close()
