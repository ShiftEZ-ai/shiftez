"""Minutes and resumable controls through Chromium and the real audited API."""
from datetime import timedelta
import re
import threading

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from apps.api import live, models as m
from apps.api.db import transaction, retry_write
from apps.worker.main import claim_job, finish_job, heartbeat_job, needs_more_time, prepare_deferred_generation, process_one
from packages.contracts.schemas import AUTO_SCHEDULE_LIMITS
from .test_be18_command_latency import worker_up
from .test_browser import ACTION_MS, holding, wait_held
from .test_browser import minutes_words, auto_setup, footer_working, wait_run_created, browser, live_server, sign_in, navigate, open_rota, open_scheduling  # noqa: F401
from .test_browser_cp_sat import cp_server  # noqa: F401
from .test_browser_rule_catalogue import shot
from .test_staff_wishes import department_settings

pytestmark = pytest.mark.browser


def confirm(page, title, action, reason, *, pending=None):
    dialog = page.get_by_role('dialog', name=title, exact=True)
    dialog.get_by_label('Reason', exact=True).fill(reason)
    with page.expect_response(lambda response: response.url.endswith('/api/commands')
                              and response.request.method == 'POST') as reply:
        dialog.get_by_role('button', name=action, exact=True).click()
        if pending:
            pending(dialog)
    assert reply.value.ok, reply.value.text()
    expect(dialog).to_have_count(0)
    return reply.value.json()


def _continue_during_redraw(page, cp_server, panel, workspace, other, reason):
    # Hold the real command before it reaches the server. The replacement must still show
    # the old result. A response delivered to the opener alone cannot update that panel.
    commands = cp_server + '/api/commands'
    jobs = cp_server + '/api/jobs?workspace_id=' + workspace['id']
    reads = []
    mounted = panel.locator('.automatic-scheduling')
    panel.get_by_role('button', name='Continue for 3 min', exact=True).click()
    # The opener is the panel under the open dialog. The last check's own redraw may land after its row says Checked, so
    # a panel taken before the press can already be gone. An open dialog holds such a redraw (app.ts holdPlanner).
    expect(page.get_by_role('dialog', name='Continue auto-schedule', exact=True)).to_be_visible()
    opener = mounted.element_handle()
    with holding(page) as held:
        held.hold(commands)

        def replace(dialog):
            nonlocal submit, replacement
            wait_held(page, held[commands], seconds=ACTION_MS / 1000)
            route, = held[commands]
            assert route.request.post_data_json['kind'] == 'job.continue'
            submit = dialog.locator('button[type=submit][aria-busy]').element_handle()
            assert opener.evaluate('node => node.isConnected')
            if other:
                open_rota(page, other['id'])
                open_scheduling(page)
            else:
                page.set_viewport_size({'width': 390, 'height': 900})
                expect(page.locator('#schedule-view .ag')).to_be_attached()
            page.wait_for_function('node => !node.isConnected', arg=opener)
            expect(mounted.locator('.auto-head small')).to_have_text((other or workspace)['name'])
            if not other:
                expect(mounted.locator('[data-run-continue]')).to_have_text('Continue for 3 min')
            replacement = mounted.element_handle()

            # Exclude reads begun before the write answered, even if they finish later.
            def answered(response):
                if response.request == route.request:
                    page.on('request', lambda request: reads.append(request) if request.url == jobs else None)

            page.on('response', answered)
            held.release(commands)

        submit = replacement = None
        result = confirm(page, 'Continue auto-schedule', 'Continue', reason, pending=replace)
    # Navigating closes the dialog early. Its submit stays busy until the handler finishes.
    page.wait_for_function('button => !button.disabled', arg=submit)
    if other:
        assert mounted.evaluate('(node, previous) => node === previous', replacement)
        expect(mounted.locator('.auto-head small')).to_have_text(other['name'])
    else:
        assert not replacement.evaluate('node => node.isConnected')
        assert reads, 'No workspace jobs read after Continue'
        # The replacement may revalidate the opener's fresh list with its ETag.
        response = reads[-1].response()
        if response.status == 304:
            previous = reads[0].response()
            assert response.headers['etag'] == previous.headers['etag']
            response = previous
        assert response.ok
        queued = [job['id'] for job in response.json()['jobs']
                  if job['kind'] == 'generation' and job['status'] == 'queued']
        assert queued == [result['job']['id']]
        expect(mounted.locator('.auto-head small')).to_have_text(workspace['name'] + ' · queued')
    return result


@pytest.mark.parametrize('width,scheme,redraw', [
    pytest.param(1440, 'light', None, id='1440-light'),
    pytest.param(390, 'dark', None, id='390-dark'),
    pytest.param(1440, 'light', 'resize', id='1440-light-resize'),
    pytest.param(1440, 'light', 'navigate', id='1440-light-navigate'),
])
def test_search_minutes_continue_extend_and_stop_are_audited(browser, cp_server, h, width, scheme, redraw):
    maximum = 8
    h.command('admin', 'department.settings', {**department_settings(h),
              'generation_defaults': {'max_search_minutes': maximum}}, h.seed['department_id'],
              h.get('admin', '/api/me')['organisation']['revision'])
    other = h.workspace('Another draft') if redraw == 'navigate' else None
    workspace = h.shift(h.workspace('Minutes and continuation'), people=[])['workspace']
    capture = f'{width}-{scheme}' + (f'-{redraw}' if redraw else '')
    before = h.detail(workspace)['shifts']
    worker_up(h)  # The page must leave both checks queued for this test's worker: without one it runs them itself.
    context, page = sign_in(browser, cp_server, 'coordinator',
                            viewport={'width': width, 'height': 900}, color_scheme=scheme)
    try:
        expect(page.locator('html')).to_have_css('color-scheme', scheme)
        open_rota(page, workspace['id'])
        open_scheduling(page)
        panel = page.locator('#auto-panel')
        auto_setup(panel, fields=False)
        minutes = panel.get_by_role('textbox', name='Search time', exact=True)
        # One unit, read and written as people read it (L10); its bounds are said in the same words.
        expect(minutes).to_have_value(minutes_words(AUTO_SCHEDULE_LIMITS['default_minutes']))
        minutes.fill(str(maximum + 1))
        expect(minutes).to_have_js_property('validationMessage', f"Between {minutes_words(AUTO_SCHEDULE_LIMITS['minimum_minutes'])} and {minutes_words(maximum)}.")
        for invalid in ('0', str(maximum + 1), '1.5'):
            minutes.fill(invalid)
            panel.get_by_role('button', name='Run auto-schedule', exact=True).click()
            assert not minutes.evaluate('(input) => input.checkValidity()')
            assert not h.get('coordinator', '/api/jobs?workspace_id=' + workspace['id'])['jobs']
        minutes.fill('7')
        shot(page, f'autoschedule-minutes-{capture}')
        panel.get_by_role('button', name='Run auto-schedule', exact=True).click()
        expect(panel.get_by_role('progressbar', name='Auto-schedule progress')).to_be_visible()
        wait_run_created(page)
        queued = h.get('coordinator', '/api/jobs?workspace_id=' + workspace['id'])['jobs'][0]
        assert queued['effective_options']['search_minutes'] == 7
        assert queued['input_fingerprint'] is None
        # D76: while queued the run offers only Cancel; more time once its search runs (below).
        add_time = panel.locator('.auto-run-actions').get_by_role('button', name=re.compile(r'^Add '))
        expect(add_time).to_have_count(0)
        expect(panel.get_by_role('button', name='Cancel auto-schedule', exact=True)).to_be_visible()

        # Progress only moves forward. Check the finished search while it still has room for another minute.
        engine = h.app.state.engine
        original = retry_write(engine, claim_job)
        assert original['id'] == queued['id']
        prepare_deferred_generation(engine, original, h.settings)
        summary = {'stage': 'summarizing', 'search_elapsed_seconds': 420}
        assert retry_write(engine, lambda db: heartbeat_job(db, original, summary))
        expect(panel.locator('.auto-stage')).to_contain_text('4/5 Checking result')
        expect(panel.get_by_role('button', name='Stop and keep best', exact=True)).to_be_enabled()
        expect(add_time).to_have_count(0)
        with transaction(engine) as db:
            result = needs_more_time(db.get(m.Job, original['id']))
        result['phase_timings'] = {'preparation_seconds': 180, 'search_seconds': 420,
                                   'validation_seconds': 0, 'summary_seconds': 0}
        assert retry_write(engine, lambda db: finish_job(db, original, result, None))
        first = h.get('coordinator', '/api/jobs/' + queued['id'])['job']
        assert first['outcome'] == 'needs_more_time'
        assert first['input_fingerprint'] and first['input_fingerprint'] == original['input']['fingerprint']
        # Expired preparation still continues the frozen inputs and explains the rebuild.
        with transaction(engine, write=True) as db:
            old = db.get(m.Job, first['id'])
            age = timedelta(days=h.settings.generation_resume_days + 1)
            old.created_at -= age
            old.started_at -= age
            old.completed_at -= age
        expect(panel.get_by_text('More search time needed', exact=True)).to_be_visible()
        expect(panel).to_contain_text('Saved inputs are kept.')
        expect(panel).to_contain_text('preparation stopped early runs again.')
        # A later whole-rota check must leave the unfinished generation reachable, including after reload.
        # D76: the check is the footer's working item; the panel keeps showing the run that needs more time.
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.post_data_json.get('kind') == 'job.create') as check_one:
            panel.get_by_role('button', name='Check the whole rota', exact=True).click()
        if width != 390:  # on a phone the sheet covers the footer; its "+N" holds the check (test_browser_planner_phone)
            footer_working(page, 'Waiting to check')  # queued: the one wording rule (DL D-063, kept by DL-018 + Master 10 Nov)
        expect(panel.locator('.auto-outcome').filter(has_text='More search time needed')).to_be_visible()
        expect(panel.get_by_role('button', name='Cancel check', exact=True)).to_have_count(0)
        expect(panel.get_by_role('button', name='Stop and keep best', exact=True)).to_have_count(0)
        check_id = check_one.value.json()['job']['id']
        pending = h.get('coordinator', f'/api/jobs/{check_id}/status')['job']
        assert (pending['id'], pending['kind'], pending['status']) == (check_id, 'validation', 'queued')
        assert process_one(h.app.state.engine)
        checked = h.get('coordinator', '/api/jobs?workspace_id=' + workspace['id'])['jobs'][0]
        assert checked['kind'] == 'validation' and checked['status'] == 'succeeded'
        assert checked['id'] == check_one.value.json()['job']['id']
        expect(panel.locator('.auto-outcome').filter(has_text='More search time needed')).to_be_visible()
        page.reload()
        open_rota(page, workspace['id'])
        open_scheduling(page)
        expect(panel.locator('.auto-outcome').filter(has_text='More search time needed')).to_be_visible()
        more = panel.get_by_role('textbox', name='More search time', exact=True)
        more.fill('3')
        # Checking again redraws the panel without changing the generation being continued.
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.post_data_json.get('kind') == 'job.create') as check_two:
            panel.get_by_role('button', name='Check the whole rota', exact=True).click()
        if width != 390:
            footer_working(page, 'Waiting to check')  # queued: the one wording rule (DL D-063, kept by DL-018 + Master 10 Nov)
        check_id = check_two.value.json()['job']['id']
        pending = h.get('coordinator', f'/api/jobs/{check_id}/status')['job']
        assert (pending['id'], pending['kind'], pending['status']) == (check_id, 'validation', 'queued')
        assert process_one(h.app.state.engine)
        expect(panel.locator('.auto-outcome').filter(has_text='More search time needed')).to_be_visible()
        expect(more).to_have_value(minutes_words(3))  # kept across the redraw, written as the app writes times (83ae3d14b)
        shot(page, f'autoschedule-continue-{capture}')
        if redraw:
            # Both checks have ended. The original cases still continue at the first opportunity on both widths.
            expect(panel.locator('.run-list li').filter(has_text='Full rota check')
                   .filter(has_text='Checked')).to_have_count(2)
        attempts = []

        def record(request):
            if request.url.endswith('/api/commands') and request.method == 'POST':
                command = request.post_data_json
                if command['kind'] == 'job.continue':
                    attempts.append(command['target_id'])

        page.on('request', record)
        reason = 'Continue the synthetic prepared attempt'
        if redraw:
            continued = _continue_during_redraw(page, cp_server, panel, workspace, other, reason)
        else:
            panel.get_by_role('button', name='Continue for 3 min', exact=True).click()
            continued = confirm(page, 'Continue auto-schedule', 'Continue', reason)
        resumed = continued['job']
        assert continued['preparation_expired']
        expect(page.locator('.toast').filter(has_text='Cached preparation expired. This attempt rebuilds from your saved inputs.')).to_be_visible()
        assert resumed['id'] != first['id'] and resumed['input_fingerprint'] == first['input_fingerprint']
        assert resumed['effective_options']['search_minutes'] == 3
        second = check_two.value.json()['job']
        assert (first['kind'], second['kind']) == ('generation', 'validation')
        assert len({first['id'], checked['id'], second['id'], resumed['id']}) == 4
        assert (resumed['kind'], resumed['status']) == ('generation', 'queued')
        if other:
            open_rota(page, workspace['id'])
            open_scheduling(page)
        expect(panel.get_by_role('progressbar', name='Auto-schedule progress')).to_be_visible()
        assert panel.get_by_role('button', name='Cancel auto-schedule', exact=True).is_visible()
        assert panel.get_by_role('button', name=re.compile(r'^Continue\b')).count() == 0
        assert attempts == [first['id']]
        claim = retry_write(engine, claim_job)
        assert claim['id'] == resumed['id']
        prepare_deferred_generation(engine, claim, h.settings)
        assert claim['input']['fingerprint'] == first['input_fingerprint']
        assert retry_write(engine, lambda db: heartbeat_job(db, claim, {'stage': 'finding'}))
        expect(panel.locator('.auto-stage')).to_contain_text('Searching')
        expect(panel.get_by_role('button', name='Add 5 min', exact=True)).to_be_enabled()
        panel.get_by_role('button', name='Add 5 min', exact=True).click()
        dialog = page.get_by_role('dialog', name='Add search time', exact=True)
        more = dialog.get_by_role('textbox', name='Time to add', exact=True)
        expect(more).to_have_value('5 min')
        more.fill('6 min')
        expect(more).to_have_js_property('validationMessage', 'Between 1 min and 5 min.')  # up to the room left
        more.fill('4 min')
        extended = confirm(page, 'Add search time', 'Add time', 'Allow four more search minutes')['job']
        assert extended['search_control']['minutes'] == 7
        # The remaining minute is usable; a five-minute default must not disable it.
        panel.get_by_role('button', name='Add 1 min', exact=True).click()
        dialog = page.get_by_role('dialog', name='Add search time', exact=True)
        expect(dialog.get_by_role('textbox', name='Time to add', exact=True)).to_have_value('1 min')
        extended = confirm(page, 'Add search time', 'Add time', 'Use the remaining search minute')['job']
        assert extended['search_control']['minutes'] == 8
        expect(add_time).to_have_count(0)
        panel.get_by_role('button', name='Stop and keep best', exact=True).click()
        stopped = confirm(page, 'Stop and keep best', 'Stop and keep best', 'Keep all prepared work')['job']
        assert stopped['search_control']['stop']
        expect(panel.get_by_role('button', name='Keeping the best result…', exact=True)).to_be_disabled()
        shot(page, f'autoschedule-stop-{capture}')
        assert attempts == [first['id']]
        assert h.detail(workspace)['shifts'] == before
        with transaction(engine) as db:
            events = set(db.execute(select(m.AuditEvent.target_id, m.AuditEvent.action, m.AuditEvent.reason).where(
                m.AuditEvent.target_id.in_([first['id'], resumed['id']]))))
        assert {(first['id'], 'job.continue', 'Continue the synthetic prepared attempt'),
                (resumed['id'], 'job.add_time', 'Allow four more search minutes'),
                (resumed['id'], 'job.add_time', 'Use the remaining search minute'),
                (resumed['id'], 'job.stop_keep_best', 'Keep all prepared work')}.issubset(events)
    finally:
        context.close()


def needs_more_time_job(h, workspace):
    """An auto-schedule run of this draft that ended needing more search time."""
    engine = h.app.state.engine
    h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'}, None,
              h.detail(workspace)['workspace']['revision'])
    job = retry_write(engine, claim_job)
    prepare_deferred_generation(engine, job, h.settings)
    with transaction(engine) as db:
        result = needs_more_time(db.get(m.Job, job['id']))
    assert retry_write(engine, lambda db: finish_job(db, job, result, None))
    return job


def needs_more_time_run(h, name):
    """A draft whose latest auto-schedule run needs more search time, with a worker up for its checks."""
    workspace = h.shift(h.workspace(name), people=[])['workspace']
    worker_up(h)
    return workspace, needs_more_time_job(h, workspace)


def _finish_check_with_full_redraw(h):
    """Run the queued check without its scoped check-only SSE pulse, then wake the department with an
    unscoped pulse so the Schedule runs a full redraw (fetching /api/schedule/sessions) rather than
    patching the held draft in place."""
    caller_tid = threading.get_ident()
    original_changed = live.changed

    def suppress_caller(*args, **kwargs):
        if threading.get_ident() != caller_tid:
            original_changed(*args, **kwargs)

    live.changed = suppress_caller
    try:
        assert process_one(h.app.state.engine)
    finally:
        live.changed = original_changed
    live.changed(h.seed['department_id'])


def test_continue_shows_its_run_when_a_redraw_read_the_jobs_before_it(browser, cp_server, h):
    """A redraw reads the job list, Continue starts a run, then the redraw reads the earlier run: superseded by now. The
    panel shows the new run's progress and Cancel, never the setup form in their place."""
    workspace, first = needs_more_time_run(h, 'Continue during a redraw')
    context, page = sign_in(browser, cp_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        open_rota(page, workspace['id'])
        open_scheduling(page)
        panel = page.locator('#auto-panel')
        go = panel.locator('[data-run-continue]')
        expect(go).to_be_visible()
        sessions = re.compile(r'/api/schedule/sessions')
        earlier, jobs = cp_server + '/api/jobs/' + first['id'], cp_server + '/api/jobs?workspace_id=' + workspace['id']
        with holding(page) as held:
            panel.get_by_role('button', name='Check the whole rota', exact=True).click()
            footer_working(page, 'Waiting to check')
            held.hold(sessions)
            _finish_check_with_full_redraw(h)
            wait_held(page, held[sessions])
            # The redraw has its job list. Its new panel now asks for the earlier run, and waits for it.
            held.hold(earlier)
            held.release(sessions)
            wait_held(page, held[earlier])
            go.click()
            dialog = page.get_by_role('dialog', name='Continue auto-schedule', exact=True)
            dialog.get_by_label('Reason', exact=True).fill('More time for the prepared run')
            held.hold(jobs)
            dialog.get_by_role('button', name='Continue', exact=True).click()
            wait_held(page, held[jobs])  # the new run exists; the panel on screen is reading the list with it
            reading = len(held[jobs])
            with page.expect_response(lambda r: r.url == earlier) as superseded:
                held.release(earlier)
            assert superseded.value.json()['job']['currency'] == 'superseded'
            # That redraw was built from the older list and gave way to the save. The next one asks for the list again.
            wait_held(page, held[jobs], count=reading + 1)
            held.release(jobs)
        expect(dialog).to_have_count(0)
        expect(panel.get_by_role('progressbar', name='Auto-schedule progress')).to_be_visible()
        expect(panel.get_by_role('button', name='Cancel auto-schedule', exact=True)).to_be_visible()
        expect(panel.locator('.auto-body')).to_have_attribute('data-state', 'run')
    finally:
        context.close()


def test_a_finished_check_keeps_the_readers_place_in_the_panel(browser, cp_server, h):
    """A finished rota check draws the page again with a new panel. The person reading it keeps their scroll, their
    focus and the minutes they typed; opened over that redraw, the Continue dialog keeps its own panel."""
    workspace, _ = needs_more_time_run(h, 'Reading the panel')
    # A short window, so the panel scrolls.
    context, page = sign_in(browser, cp_server, 'coordinator', viewport={'width': 1440, 'height': 520})
    try:
        open_rota(page, workspace['id'])
        open_scheduling(page)
        panel = page.locator('#auto-panel')
        more = panel.get_by_role('textbox', name='More search time', exact=True)
        more.fill('3')
        sessions = re.compile(r'/api/schedule/sessions')
        for dialog_open in (False, True):
            with holding(page) as held:
                panel.get_by_role('button', name='Check the whole rota', exact=True).click()
                footer_working(page, 'Waiting to check')
                held.hold(sessions)
                _finish_check_with_full_redraw(h)
                wait_held(page, held[sessions])  # the page's redraw has begun and waits for its sessions
                review = panel.locator('.run-list').get_by_role('button').last
                review.focus()
                label = review.get_attribute('aria-label')
                body = panel.locator('.auto-body')
                top = body.evaluate('n => {n.scrollTop = n.scrollHeight; return n.scrollTop}')
                assert top > 40, 'the panel scrolls'
                shown = panel.locator('.automatic-scheduling').element_handle()
                if dialog_open:
                    panel.get_by_role('button', name='Continue for 3 min', exact=True).click()
                    dialog = page.get_by_role('dialog', name='Continue auto-schedule', exact=True)
                    dialog.get_by_label('Reason', exact=True).fill('Still writing')
                    held.release(sessions)
                    # The redraw has read everything and given way: the page says it is loaded again.
                    expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule')
                    assert shown.evaluate('n => n.isConnected')
                    expect(dialog.get_by_label('Reason', exact=True)).to_have_value('Still writing')
                    expect(dialog.get_by_label('Reason', exact=True)).to_be_focused()
                else:
                    held.release(sessions)
                    page.wait_for_function('n => !n.isConnected', arg=shown)
                    expect(more).to_have_value(minutes_words(3))
                    expect(panel.locator('.run-list').get_by_role('button', name=label, exact=True)).to_be_focused()
            assert abs(body.evaluate('n => n.scrollTop') - top) <= 1
    finally:
        context.close()


def test_department_search_maximum_saves_validates_and_undoes(browser, cp_server, h):
    context, page = sign_in(browser, cp_server, 'admin')
    try:
        navigate(page, 'configuration/auto_schedule')
        page.get_by_role('tab', name='Main choices', exact=True).click()
        maximum = page.get_by_role('textbox', name='Maximum search time', exact=True)
        minutes = page.get_by_role('textbox', name='Search time', exact=True)
        maximum.fill('9 min')
        minutes.fill('10 min')
        expect(minutes).to_have_js_property('validationMessage', 'Between 1 min and 9 min.')  # the ceiling follows the maximum
        page.get_by_role('button', name='Save defaults', exact=True).click()
        assert not minutes.evaluate('(input) => input.checkValidity()')
        expect(page.get_by_role('dialog')).to_have_count(0)
        minutes.fill('7 min')
        page.get_by_role('button', name='Save defaults', exact=True).click()
        confirm(page, 'Save auto-schedule defaults', 'Save defaults', 'Set the department search limit')
        defaults = h.get('admin', '/api/me')['department']['generation_defaults']
        assert defaults['max_search_minutes'] == 9 and defaults['search_minutes'] == 7
        page.get_by_role('button', name='Undo', exact=True).click()
        expect(maximum).to_have_value(minutes_words(AUTO_SCHEDULE_LIMITS['default_max_minutes']))
        page.reload()
        page.get_by_role('tab', name='Main choices', exact=True).click()
        expect(page.get_by_role('textbox', name='Search time', exact=True)).to_have_value(
            minutes_words(AUTO_SCHEDULE_LIMITS['default_minutes']))
    finally:
        context.close()


def test_draft_panel_shows_the_search_time_captured_with_the_draft(browser, cp_server, h):
    """A draft runs with the auto-schedule settings captured when it started: after the department's default moves on,
    its set-up panel still shows the captured search time, and the department keeps its new value."""
    captured, current = 4, 6

    def department_minutes(minutes):
        h.command('admin', 'department.settings', {**department_settings(h),
                  'generation_defaults': {'search_minutes': minutes}}, h.seed['department_id'],
                  h.get('admin', '/api/me')['organisation']['revision'])

    department_minutes(captured)
    workspace = h.shift(h.workspace('Captured search time'), people=[])['workspace']
    department_minutes(current)
    assert h.get('coordinator', '/api/jobs?workspace_id=' + workspace['id'])['generation_defaults']['search_minutes'] == captured
    assert h.get('admin', '/api/me')['department']['generation_defaults']['search_minutes'] == current
    context, page = sign_in(browser, cp_server, 'coordinator')
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    try:
        open_rota(page, workspace['id'])
        open_scheduling(page)
        panel = page.locator('#auto-panel')
        auto_setup(panel, fields=False)
        expect(panel.get_by_role('textbox', name='Search time', exact=True)).to_have_value(minutes_words(captured))
        assert errors == []
    finally:
        context.close()
