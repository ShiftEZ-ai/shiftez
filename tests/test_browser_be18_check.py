"""Resume the real complete check queued by an assignment edit, through the existing UI."""
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.worker.main import process_one
from packages.contracts.schemas import JOB_STOPS
from .test_browser import browser, holding, live_server, route_fetch, sign_in, navigate, wait_held, wait_until, pause_clock, reads_settled
from .test_be18_command_latency import edit, optional_type, worker_up
from .test_browser_live_scopes import command
from .browser_acceptance_support import shot

pytestmark = pytest.mark.browser
COMMANDS = re.compile(r'.*/api/commands$')
# The take-over's audited reason is the client's own (one place), read here and never copied.
RULE = (Path(__file__).parents[1] / 'apps/web/src/rule_check_api.ts').read_text(encoding='utf-8')
TAKEN_OVER = re.search(r"CHECK_TAKEN_OVER='([^']+)'", RULE).group(1)
CHECK_WORDS = re.compile('Waiting to check|Checking the rota')


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_implicit_complete_check_is_visible_and_worker_completion_refreshes_the_page(h, browser, live_server, theme):
    w = h.shift(h.workspace())['workspace']
    shift = h.detail(w)['shifts'][0]
    worker_up(h)
    w = edit(h, w, shift, [])['workspace']
    job = h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'][0]
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.emulate_media(color_scheme=theme)
        navigate(page, 'schedule/week/2026-10-04?edit=' + w['id'])
        # D76: the check is the footer's working item with its Cancel; it never opens the Auto-schedule panel.
        # DL D-063, kept by DL-018 (Design Lead) + Master 10 Nov: one wording rule; a queued check says Waiting to check
        progress = page.locator('.app-footer').locator('[data-check-line]').filter(has_text=re.compile('Waiting to check|Checking the rota'))
        expect(progress).to_contain_text('Waiting to check')
        expect(page.get_by_role('button', name='Cancel: waiting to check', exact=True)).to_be_visible()
        expect(page.locator('#auto-panel')).to_be_hidden()
        jobs = h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs']
        assert [row['id'] for row in jobs] == [job['id']]
        shot(page, 'be18-' + theme + '-checking', full_page=False)
        assert process_one(h.app.state.engine)
        expect(progress).to_have_count(0)
        if theme == 'light':
            with transaction(h.app.state.engine) as db:
                assert not db.get(m.Workspace, w['id']).validation.get('scope')
                assert db.get(m.Job, job['id']).status == 'succeeded'
        shot(page, 'be18-' + theme + '-complete', full_page=False)
    finally:
        context.close()


def unserved_check(h):
    """A complete check an edit queued (a worker heartbeat is recent) that no worker ever starts."""
    w = h.shift(h.workspace())['workspace']
    worker_up(h)
    w = edit(h, w, h.detail(w)['shifts'][0], [])['workspace']
    return w, h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'][0]


def bound_ms(h, w):
    """maintenance: the bound is the server's heartbeat window on the rota's summary (a live worker: wait for it), never a copy."""
    summary = h.get('coordinator', '/api/workspaces/' + w['id'] + '/summary')
    assert summary['worker_liveness'] == 'running'
    return summary['worker_heartbeat_max_age_seconds'] * 1000


def watch_takeover(page, validate):
    """The commands a take-over sends, in order; `validate(route)` answers its synchronous check."""
    sent = []

    def commands(route):
        body = route.request.post_data_json or {}
        if body.get('kind') not in ('job.cancel', 'workspace.validate'):
            return route.continue_()
        sent.append(body)
        return validate(route) if body['kind'] == 'workspace.validate' else route.continue_()
    page.route(COMMANDS, commands)
    return sent


def test_a_queued_check_nobody_starts_is_taken_over_by_the_page_once(h, browser, live_server):
    """DL-018 + Master 10 Nov 2026, the one automatic fallback: at the bound the page stops the queued job as Cancel does
    (audited, with the reason Operations counts), only then checks the rota itself, and never tries a second time."""
    w, job = unserved_check(h)
    BOUND = bound_ms(h, w)
    context, page = sign_in(browser, live_server, 'coordinator')
    held = []
    try:
        page.clock.install()
        sent = watch_takeover(page, held.append)  # the page's own check is held: its words can be read while it runs
        with holding(page) as reads:
            summary_url = live_server + '/api/workspaces/' + w['id'] + '/summary?view=worker'
            reads.hold(summary_url)
            navigate(page, 'schedule/week/2026-10-04?edit=' + w['id'])
            footer = page.locator('.app-footer')
            progress = footer.locator('[data-check-line]').filter(has_text=CHECK_WORDS)
            expect(progress).to_contain_text('Waiting to check')  # DL-018: queued, unchanged
            wait_held(page, reads[summary_url])
            remaining = min(10_000, BOUND // 2)
            # Change the job's age without firing timers while the summary is held.
            page.clock.set_system_time(datetime.fromisoformat(job['created_at']) + timedelta(milliseconds=BOUND - remaining))
            with page.expect_response(lambda response: response.url == summary_url) as summary:
                reads.release(summary_url)
            assert summary.value.ok
            summary.value.finished()
            expect(progress).to_contain_text('Waiting to check')
            assert not sent
        page.clock.run_for(remaining + 1_000)
        wait_held(page, held)
        expect(progress).to_contain_text('Checking the rota')  # DL-018: without a click
        expect(footer.get_by_role('button', name=re.compile('^Cancel: '))).to_have_count(0)  # the server cannot stop this one
        # Stopped first, then checked: one job.cancel, one synchronous check, no two jobs.
        assert [c['kind'] for c in sent] == ['job.cancel', 'workspace.validate']
        assert sent[0]['target_id'] == job['id'] and sent[0]['payload'] == {'reason': TAKEN_OVER, 'only_if_queued': True}
        assert sent[1]['target_id'] == w['id'] and sent[1]['payload']['automatic'] is True
        with transaction(h.app.state.engine) as db:
            assert db.get(m.Job, job['id']).status == 'cancelled'
            # Recorded where Operations can count it: the cancel's audit entry carries the fixed reason.
            assert db.query(m.AuditEvent).filter_by(target_id=job['id'], reason=TAKEN_OVER).count() == 1
        held[0].continue_()
        expect(progress).to_have_count(0)
        page.clock.run_for(BOUND * 2)
        assert [c['kind'] for c in sent] == ['job.cancel', 'workspace.validate']  # one automatic attempt, never a loop
        assert [row['id'] for row in h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs']] == [job['id']]
        with transaction(h.app.state.engine) as db:
            assert not db.get(m.Workspace, w['id']).validation.get('scope')  # the complete check landed
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_a_check_refused_for_the_persons_own_access_only_says_so(h, browser, live_server):
    """DL-018 + DL-007: a check job refused for the person's own access reads "Check stopped" on a disabled pill that
    points to the line saying why; nothing offers a check the person cannot run, and the page asks for none.
    The refusal is the worker's own outcome written on the real job (apps/worker/main.py: failed, ACCESS_REVOKED) and read
    through the real status endpoint. The role itself is not removed: that also changes the signed-in page's session,
    which is another journey."""
    w, job = unserved_check(h)
    BOUND = bound_ms(h, w)
    context, page = sign_in(browser, live_server, 'coordinator')
    checks = []
    try:
        # Keep the browser clock aligned with the job's pinned server timestamp instead of jumping to wall-clock time.
        page.clock.install(time=datetime.fromisoformat(job['created_at']))
        page.on('request', lambda r: checks.append(r.post_data_json['kind']) if r.method == 'POST' and COMMANDS.match(r.url)
                and (r.post_data_json or {}).get('kind') in ('job.create', 'workspace.validate') else None)
        with holding(page) as held:
            summary_url = live_server + '/api/workspaces/' + w['id'] + '/summary?view=worker'
            status_url = live_server + '/api/jobs/' + job['id'] + '/status'
            held.hold(summary_url)
            held.hold(status_url)
            navigate(page, 'schedule/week/2026-10-04?edit=' + w['id'])
            footer = page.locator('.app-footer')
            progress = footer.locator('[data-check-line]').filter(has_text=CHECK_WORDS)
            expect(progress).to_contain_text('Waiting to check')
            wait_held(page, held[summary_url])
            with page.expect_response(lambda response: response.url == summary_url) as summary:
                held.release(summary_url)
            assert summary.value.ok
            page.clock.run_for(1_000)  # advance to the first queued-job status read, never real time
            wait_held(page, held[status_url])
            expect(footer.get_by_role('button', name='Cancel: waiting to check', exact=True)).to_be_visible()  # the job is joined
            with transaction(h.app.state.engine, write=True) as db:
                row = db.get(m.Job, job['id'])
                row.status, row.error_code, row.completed_at = 'failed', 'ACCESS_REVOKED', m.now()
                row.revision += 1
            line = page.locator('#main .check-stopped')
            with page.expect_response(lambda response: response.url == status_url) as status:
                held.release(status_url)
            assert status.value.ok
            stop = JOB_STOPS['validation']['ACCESS_REVOKED']
            said = r'^The check stopped( after \d+:\d\d)?\. ' + re.escape(f"{stop['what']} {stop['next']}") + '$'
            expect(line).to_have_text(re.compile(said))  # what happened, whether anything changed and what to do
            expect(line.get_by_role('button')).to_have_count(0)  # the line offers no check
            pill = footer.get_by_role('button', name='Check stopped', exact=True)
            expect(pill).to_be_disabled()
            assert pill.evaluate('b => b.tagName') == 'BUTTON'
            expect(pill).to_have_attribute('aria-describedby', line.get_attribute('id'))  # DL-007: disabled, and says why
            expect(pill).to_have_accessible_description(re.compile(said))
            expect(page.get_by_role('button', name=re.compile('Check again'))).to_have_count(0)
            expect(progress).to_have_count(0)
            asked = list(checks)
            page.clock.run_for(BOUND * 2)  # past the bound: no take-over, no second attempt
            expect(pill).to_be_disabled()
            assert checks == asked and 'workspace.validate' not in checks
            with transaction(h.app.state.engine) as db:
                assert db.get(m.Job, job['id']).status == 'failed'  # not stopped again, not replaced
            assert [r['id'] for r in h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs']] == [job['id']]
    finally:
        context.close()


def test_a_take_over_that_fails_too_says_the_check_has_not_started(h, browser, live_server):
    """DL-018: only when the page's own attempt also fails does the pill read "Check hasn't started · Check again". No
    joined job and no live job is left: nothing claims a check, and there is no second automatic attempt."""
    w, job = unserved_check(h)
    BOUND = bound_ms(h, w)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.clock.install()
        sent = watch_takeover(page, lambda route: route.fulfill(status=500, content_type='application/json',
            body='{"error":{"code":"INTERNAL","message":"Check unavailable."}}'))
        with holding(page) as held:
            summary_url = live_server + '/api/workspaces/' + w['id'] + '/summary?view=worker'
            status_url = live_server + '/api/jobs/' + job['id'] + '/status'
            held.hold(summary_url)
            held.hold(status_url)
            navigate(page, 'schedule/week/2026-10-04?edit=' + w['id'])
            footer = page.locator('.app-footer')
            progress = footer.locator('[data-check-line]').filter(has_text=CHECK_WORDS)
            expect(progress).to_contain_text('Waiting to check')
            wait_held(page, held[summary_url])
            with page.expect_response(lambda response: response.url == summary_url) as summary:
                held.release(summary_url)
            assert summary.value.ok
            page.clock.run_for(1_000)  # advance to the first queued-job status read, never real time
            wait_held(page, held[status_url])
            with page.expect_response(lambda response: response.url == status_url) as status:
                held.release(status_url)
            assert status.value.ok
            page.clock.run_for(BOUND)
            again = footer.get_by_role('button', name="Check hasn't started · Check again")  # DL-018: the person's view
            expect(again).to_be_visible()
            expect(progress).to_have_count(0)  # no joined job, no live job: nothing claims a check
            expect(page.locator('#main .check-stopped')).to_have_count(0)  # it never started: not "The check stopped"
            assert [c['kind'] for c in sent] == ['job.cancel', 'workspace.validate']
            page.clock.run_for(BOUND * 2)
            expect(again).to_be_visible()
            expect(progress).to_have_count(0)
            assert [c['kind'] for c in sent] == ['job.cancel', 'workspace.validate']  # never a second automatic attempt
            assert [row['id'] for row in h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs']] == [job['id']]
            # The person's own Check again is the next attempt.
            page.unroute(COMMANDS)
            again.click()
            expect(page.locator('.toast').filter(has_text='Checked')).to_be_visible()
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_all_checks_opened_just_after_the_pages_own_check_shows_that_check(h, browser, live_server):
    """The page's own check landing patches the rota it holds and forgets the replies kept from before it (an opening
    answers from a kept reply, api.ts keptReply): All checks opened at once draws the checked rota, never a reply read
    while the check was queued with "needs checking". Live updates stay pending, so no other change forgets them first."""
    w, job = unserved_check(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.route('**/api/pulse', lambda route: None)
        page.route(re.compile(r'/api/events(\?|$)'), lambda route: None)
        page.evaluate("dispatchEvent(new Event('job-subscriptions-changed'))")  # the open stream reconnects into the hold
        status = []
        page.on('request', lambda r: status.append(r) if r.url.endswith('/api/jobs/' + job['id'] + '/status') else None)
        navigate(page, 'schedule/list/2026-10-04?edit=' + w['id'])  # a view that reads the whole rota
        progress = page.locator('.app-footer').locator('[data-check-line]').filter(has_text=CHECK_WORDS)
        expect(progress).to_contain_text('Waiting to check')
        wait_until(page, lambda: status, 'the page never joined the queued rota check')
        # Another view reads the whole rota again while the check is still queued: the reply an opening may answer from.
        navigate(page, 'schedule/people/2026-10-04?edit=' + w['id'])
        assert process_one(h.app.state.engine)
        page.evaluate("dispatchEvent(new CustomEvent('jobs-changed', {detail: null}))")  # the held stream's wake
        expect(progress).to_have_count(0)
        # Every count All checks draws, its first draw included (a kept reply is drawn before any read again).
        page.evaluate("""() => {window.__counts = [];
            new MutationObserver(() => {const c = document.querySelector('.issues-counts');
                if (c && c.textContent) window.__counts.push(c.textContent);})
            .observe(document.body, {subtree: true, childList: true, characterData: true});}""")
        navigate(page, f"schedule/issues?draft={w['id']}&view=checks")
        expect(page.locator('.issues-head')).to_be_visible()
        expect(page.locator('.issues-counts')).not_to_contain_text('needs checking')
        expect(page.get_by_role('button', name='Check rota', exact=True)).to_be_hidden()
        drawn = page.evaluate('window.__counts')
        assert drawn and not any('needs checking' in text for text in drawn), drawn
        current = h.detail(w)
        assert current['workspace']['validation']['fingerprint'] == current['current_fingerprint']
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.both_looks
def test_undo_on_hand_edit_settles_footer_after_dropped_status_poll_and_sse_reconnect(h, browser, live_server):
    """Issue 3092: Undo on a hand edit followed by a dropped connection on the job-status poll and SSE stream while the
    check is still running (then finishes on the server) must recover without showing 'Check stopped' or leaving
    'Checking the rota' stuck, and must release Submit once the check lands."""
    from .test_browser_planner import two_people_week
    w = two_people_week(h, 'Undo drop recovery')
    worker_up(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        page.route('**/health/service', lambda route: route.fulfill(status=200, json={'status': 'ok'}))
        navigate(page, f"schedule/week/2026-10-04?edit={w['id']}")
        chips = page.locator('.wk-grid button.pchip.draggable')
        expect(chips).to_have_count(2)
        # Hand edit: remove one assignment, then let its whole-rota check settle first.
        chips.nth(1).click(button='right')
        page.get_by_role('menuitem', name=re.compile('^Remove')).click()
        expect(chips).to_have_count(1)
        for _ in range(4):
            if not process_one(h.app.state.engine):
                break
        footer = page.locator('.app-footer')
        progress = footer.locator('[data-check-line]').filter(has_text=CHECK_WORDS)
        expect(progress).to_have_count(0, timeout=20000)

        # First /status poll reports running (so footer shows "Checking the rota"), then the next poll + SSE drop
        # while the check is still in flight on the server.
        state = {'polls': 0, 'dropped': 0, 'drop_on': False}

        def route_status(route):
            state['polls'] += 1
            if state['polls'] == 1:
                resp = route_fetch(route)
                body = resp.json()
                body['job'] = {**body['job'], 'status': 'running', 'delta': None}
                state['drop_on'] = True
                return route.fulfill(response=resp, json=body)
            if state['drop_on']:
                state['dropped'] += 1
                return route.abort('failed')
            return route.continue_()

        page.route(re.compile(r'.*/api/jobs/[^/?]+/status$'), route_status)
        page.route(re.compile(r'/api/events(\?|$)'), lambda route: route.abort('failed') if state['drop_on'] else route.continue_())

        # Click toolbar Undo on the hand edit.
        undo_btn = page.locator('.planner-bar [data-undo-edit]')
        expect(undo_btn).not_to_have_attribute('aria-disabled', 'true')
        with page.expect_response(lambda r: r.request.method == 'POST' and COMMANDS.match(r.url)
                                  and (r.request.post_data_json or {}).get('kind') == 'workspace.undo'):
            undo_btn.click()
        expect(chips).to_have_count(2)
        expect(progress).to_contain_text('Checking the rota', timeout=20000)
        submit = page.locator('.planner-bar').get_by_role('button', name='Submit for review…', exact=True)
        expect(submit).to_have_attribute('aria-disabled', 'true')

        # Wait for at least two dropped status polls BEFORE the server finishes the check:
        # awaitJob must retry transient connection drops instead of aborting on the first drop and showing "The check stopped".
        wait_until(page, lambda: state['dropped'] >= 2, 'awaitJob did not retry after a dropped status poll')
        expect(page.locator('#main .check-stopped')).to_have_count(0)
        expect(progress).to_contain_text('Checking the rota')
        # Now the server finishes the check and connectivity returns.
        assert process_one(h.app.state.engine)
        with transaction(h.app.state.engine) as db:
            ws = db.get(m.Workspace, w['id'])
            assert not (ws.validation or {}).get('scope')
        state['drop_on'] = False
        expect(progress).to_have_count(0, timeout=20000)
        expect(page.locator('#main .check-stopped')).to_have_count(0)
        expect(footer).not_to_contain_text('Check stopped')
        expect(submit).not_to_have_attribute('aria-disabled', 'true', timeout=20000)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_undo_check_settles_after_dropped_settle_redraw_and_missed_worker_pulse(h, browser, live_server):
    """Issue 3092: when the server finishes the Undo whole-rota check, the worker completion SSE pulse arrives while
    autoChecking still holds the job, and settle()'s redraw hits a connection drop on /api/workspaces (keeping the old
    'Checking the rota' footer on screen), the footer must recover once connectivity returns instead of staying stuck."""
    from .test_browser_planner import two_people_week
    w = two_people_week(h, 'Undo missed settle recovery')
    worker_up(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        page.route('**/health/service', lambda route: route.fulfill(status=200, json={'status': 'ok'}))
        navigate(page, f"schedule/week/2026-10-04?edit={w['id']}")
        chips = page.locator('.wk-grid button.pchip.draggable')
        expect(chips).to_have_count(2)
        chips.nth(1).click(button='right')
        page.get_by_role('menuitem', name=re.compile('^Remove')).click()
        expect(chips).to_have_count(1)
        for _ in range(4):
            if not process_one(h.app.state.engine):
                break
        footer = page.locator('.app-footer')
        progress = footer.locator('[data-check-line]').filter(has_text=CHECK_WORDS)
        expect(progress).to_have_count(0, timeout=20000)

        # Hold /status at 'running' while the server completes the job so the worker's SSE pulse arrives while
        # autoChecking && checkJob are still active. Then strip complete_check delta so settle() calls forgetSchedule()
        # and redraw() must re-read /api/workspaces, which drops once (keeping the old 'Checking the rota' DOM on screen).
        state = {'drop_list': False, 'dropped': 0, 'hold_status': True, 'running_polls_after_done': 0, 'done': False,
                 'status_in_flight': 0}
        status_pattern = re.compile(r'.*/api/jobs/[^/?]+/status$')

        def status_started(request):
            if status_pattern.match(request.url):
                state['status_in_flight'] += 1

        def status_ended(request):
            if status_pattern.match(request.url):
                state['status_in_flight'] = max(0, state['status_in_flight'] - 1)

        page.on('request', status_started)
        page.on('requestfinished', status_ended)
        page.on('requestfailed', status_ended)
        # The check's own live stream (opened when its job wait starts) is held: the only pulse it gives is the
        # worker's completion, delivered below.
        job_streams = []
        page.route(re.compile(r'/api/events\?(?:.*&)?job_id='), lambda route: job_streams.append(route))

        def status_without_delta(route):
            resp = route_fetch(route)
            body = resp.json()
            if state['hold_status']:
                if state['done']:
                    state['running_polls_after_done'] += 1
                body['job'] = {**body['job'], 'status': 'running', 'delta': None}
            else:
                body['job'] = {**body['job'], 'delta': None}
            return route.fulfill(response=resp, json=body)

        def drop_list(route):
            if state['drop_list']:
                state['dropped'] += 1
                return route.abort('failed')
            return route.continue_()

        page.route(status_pattern, status_without_delta)
        page.route(re.compile(r'.*/api/workspaces\?limit=50&offset=0$'), drop_list)

        undo_btn = page.locator('.planner-bar [data-undo-edit]')
        expect(undo_btn).not_to_have_attribute('aria-disabled', 'true')
        with page.expect_response(lambda r: r.request.method == 'POST' and COMMANDS.match(r.url)
                                  and (r.request.post_data_json or {}).get('kind') == 'workspace.undo'):
            undo_btn.click()
        expect(chips).to_have_count(2)
        expect(progress).to_contain_text('Checking the rota', timeout=20000)
        submit = page.locator('.planner-bar').get_by_role('button', name='Submit for review…', exact=True)
        expect(submit).to_have_attribute('aria-disabled', 'true')

        # Finish the check on the server; wait until the SSE completion pulse has woken /status at least once
        # (proving onPulse received and handled the worker completion pulse while autoChecking held checkJob).
        # The worker runs in this test process, and SQLite announces a change only in the process that committed it,
        # so the API process's stream would say it only at its 20 s re-check (a deployment's PostgreSQL NOTIFY reaches
        # every API process at once). Until then only the job wait's own backoff read woke /status, and a fresh rota
        # read landing first (the fallback check's first 10 s tick, before issue 3230's fix) settled the check with no
        # status read at all (issue 3280). So the pulse a deployment sends is delivered on the held stream, with the page
        # clock paused: no timer can read /status or the rota instead.
        from .test_browser_autoschedule_state import one_pulse
        check = next(j for j in h.get('coordinator', f"/api/jobs?workspace_id={w['id']}")['jobs']
                     if j['kind'] == 'validation' and j['status'] == 'queued')
        wait_until(page, lambda: any(f"job_id={check['id']}" in r.request.url for r in job_streams),
                   'the Undo check never subscribed to its job stream')
        pause_clock(page, 100)
        try:
            wait_until(page, lambda: state['status_in_flight'] == 0,
                       'a status read was still on its way before the worker ran')
            state['done'] = True
            assert process_one(h.app.state.engine)
            pulse = h.get('coordinator', '/api/pulse')
            pulse.update(changes=[{'scope': 'jobs', 'id': check['id']},
                                  {'scope': 'workspace', 'id': w['id'], 'job_id': check['id']}])
            stream = next(r for r in reversed(job_streams) if f"job_id={check['id']}" in r.request.url)
            job_streams.remove(stream)
            stream.fulfill(status=200, content_type='text/event-stream', body=one_pulse(pulse))
            wait_until(page, lambda: state['running_polls_after_done'] >= 1,
                       'SSE worker completion pulse did not arrive while check was running')
            page.clock.fast_forward(350)  # the pulse is applied after its 300 ms burst, as the stream's own would be
        finally:
            page.clock.resume()

        # Let the terminal status read land (without delta) while /api/workspaces drops so settle()'s redraw fails
        # in keep mode and leaves the old 'Checking the rota' footer with a running clock on screen.
        state['drop_list'] = True
        state['hold_status'] = False
        page.evaluate("() => window.dispatchEvent(new CustomEvent('jobs-changed', {detail: null}))")
        expect(page.locator('#main > .stale-banner')).to_be_visible(timeout=20000)
        expect(progress).to_contain_text('Checking the rota')

        # Connectivity returns and a live pulse / reconnect arrives: the footer must settle and release Submit.
        state['drop_list'] = False
        page.evaluate("() => window.dispatchEvent(new Event('online'))")
        expect(progress).to_have_count(0, timeout=10000)
        expect(submit).not_to_have_attribute('aria-disabled', 'true', timeout=10000)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_undo_check_settles_when_fresh_rota_read_arrives_while_status_poll_is_stalled(h, browser, live_server):
    """Issue 3092: if the Undo check's /status poll is stalled on a half-open dropped socket after the server has
    already finished the check, a fresh workspace read (e.g. via live pulse or view refresh) with validation_current=true
    must immediately clear 'Checking the rota' and release Submit instead of keeping checkJob's running clock stuck."""
    from .test_browser_planner import two_people_week
    w = two_people_week(h, 'Undo stalled status poll')
    worker_up(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        page.route('**/health/service', lambda route: route.fulfill(status=200, json={'status': 'ok'}))
        navigate(page, f"schedule/week/2026-10-04?edit={w['id']}")
        chips = page.locator('.wk-grid button.pchip.draggable')
        expect(chips).to_have_count(2)
        chips.nth(1).click(button='right')
        page.get_by_role('menuitem', name=re.compile('^Remove')).click()
        expect(chips).to_have_count(1)
        for _ in range(4):
            if not process_one(h.app.state.engine):
                break
        footer = page.locator('.app-footer')
        progress = footer.locator('[data-check-line]').filter(has_text=CHECK_WORDS)
        expect(progress).to_have_count(0, timeout=20000)

        # First /status poll reports 'running' (showing "Checking the rota · m:ss"), then subsequent /status polls hang
        # (simulating a half-open TCP connection after a host network drop).
        polls = {'count': 0, 'stalled': False}

        def stall_status(route):
            polls['count'] += 1
            if polls['count'] == 1:
                resp = route_fetch(route)
                body = resp.json()
                body['job'] = {**body['job'], 'status': 'running', 'delta': None}
                return route.fulfill(response=resp, json=body)
            polls['stalled'] = True
            return None  # keep hanging until unroute_all

        page.route(re.compile(r'.*/api/jobs/[^/?]+/status$'), stall_status)

        undo_btn = page.locator('.planner-bar [data-undo-edit]')
        expect(undo_btn).not_to_have_attribute('aria-disabled', 'true')
        with page.expect_response(lambda r: r.request.method == 'POST' and COMMANDS.match(r.url)
                                  and (r.request.post_data_json or {}).get('kind') == 'workspace.undo'):
            undo_btn.click()
        expect(chips).to_have_count(2)
        expect(progress).to_contain_text('Checking the rota', timeout=20000)
        submit = page.locator('.planner-bar').get_by_role('button', name='Submit for review…', exact=True)
        expect(submit).to_have_attribute('aria-disabled', 'true')

        wait_until(page, lambda: polls['stalled'], 'status poll never entered stalled state')
        # Finish the check on the server; then trigger a normal live pulse refresh (offline->online reconnect).
        assert process_one(h.app.state.engine)
        page.evaluate("() => { window.dispatchEvent(new Event('offline')); window.dispatchEvent(new Event('online')); }")
        expect(progress).to_have_count(0, timeout=10000)
        expect(submit).not_to_have_attribute('aria-disabled', 'true', timeout=10000)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_reopen_after_unclaimed_check_offers_an_explicit_retry(h, browser, live_server):
    w, job = unserved_check(h)
    age = timedelta(milliseconds=bound_ms(h, w) + 1)
    # The live server has its own clock. Age the durable queue row while no page is connected.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Job, job['id']).created_at = m.now() - age
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'schedule/week/2026-10-04?edit=' + w['id'])
        footer = page.locator('.app-footer')
        retry = footer.get_by_role('button', name="Check hasn't started · Check again")
        expect(retry).to_be_visible()
        page.reload()
        expect(retry).to_be_visible()
        expect(footer.locator('[data-check-line]')).to_have_count(0)
        assert not h.detail(w)['workspace']['validation_current']
        assert [row['id'] for row in h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs']] == [job['id']]
        retry.click()
        expect(page.locator('.toast').filter(has_text='Checked')).to_be_visible()
        expect(retry).to_have_count(0)
        assert h.detail(w)['workspace']['validation_current']
    finally:
        context.close()


def test_somebody_who_only_reads_a_draft_sees_what_must_be_fixed_after_its_check_failed(h, browser, live_server):
    """Their page never hears that a check failed: it must not say "Checking" for ever over what the last one found."""
    w, typ, person = h.workspace(), optional_type(h), h.seed['people'][0]
    for start, end in (('2026-10-05T18:00:00Z', '2026-10-06T04:00:00Z'), ('2026-10-06T07:00:00Z', '2026-10-06T10:00:00Z')):
        w = h.shift(w, start, end, people=[person], typ=typ)['workspace']
    h.policy({'kind': 'min_rest', 'hours': 11})
    w = h.lifecycle(h.refresh_draft_baseline(h.detail(w)['workspace']), 'validate')['workspace']
    worker_up(h)
    for i, s in enumerate(h.detail(w)['shifts'], 1):
        w = edit(h, w, s, [*s['participants'], {'person_id': h.seed['people'][i], 'start': s['start'], 'end': s['end']}])['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        job = db.scalar(select(m.Job).where(m.Job.workspace_id == w['id'], m.Job.kind == 'validation', m.Job.status == 'queued'))
        job.status, job.error_code, job.completed_at = 'failed', 'CHECK_FAILED', m.now()
    context, page = sign_in(browser, live_server, 'approver')
    try:
        navigate(page, 'schedule/week/2026-10-05?edit=' + w['id'])
        grid = page.locator('#schedule-view')
        expect(grid.locator('.wk-cell .iss-mark.error').first).to_be_visible()
        expect(grid.get_by_role('img', name='Not checked since the last change').first).to_be_visible()
        expect(grid.get_by_role('img', name=re.compile('^Checking'))).to_have_count(0)
        expect(page.locator('.app-footer')).not_to_contain_text(CHECK_WORDS)
    finally:
        context.close()


def test_an_approver_reads_checking_while_a_coordinators_edit_is_checked_and_the_old_must_fix_only_when_no_check_is_left(h, browser, live_server):
    """Two people: the coordinator edits, the approver has the rota open and cannot follow its job. During an ordinary
    check their page says "Checking" and shows nothing of the old check; when that check failed, what had to be fixed
    is back with "Not checked since the last change"; the next check's answer replaces it."""
    from .test_browser_new_schedule_layouts import show_new
    first, second = h.seed['people'][:2]
    w = h.shift(h.workspace(), people=[first])['workspace']
    w = h.shift(w, people=[first], start='2026-10-04T09:00:00+02:00', end='2026-10-04T11:00:00+02:00')['workspace']  # the same person twice
    w = h.shift(w, people=[second], start='2026-10-07T08:00:00+02:00', end='2026-10-07T12:00:00+02:00')['workspace']
    shift = h.detail(w)['shifts'][0]
    # The coordinator saves on their own page: the running server names the change to every open page. One made in the test's
    # own process is named to nobody, and a check run there moves no counter that the stream looks at every 20 s.
    other, planner = sign_in(browser, live_server, 'coordinator')
    context, page = sign_in(browser, live_server, 'approver', {'width': 1440, 'height': 900}, todays_look=False)
    try:
        show_new(page, f"schedule/week/2026-10-05?edit={w['id']}")
        grid = page.locator('#schedule-view')
        marks, checking = grid.locator('.wk-cell .iss-mark.error'), grid.get_by_role('img', name=re.compile('^Checking'))
        left = grid.get_by_role('img', name=re.compile('^Not checked since the last change'))
        expect(marks.first).to_be_visible()
        expect(checking).to_have_count(0)
        worker_up(h)
        command(planner, 'shift.update', {**{key: shift[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')},
                'workspace_id': w['id'], 'shift_id': shift['id'], 'participants': []}, revision=w['revision'])
        expect(checking.first).to_be_visible()
        expect(left).to_have_count(0)
        expect(marks).to_have_count(0)
        expect(grid).not_to_contain_text('0/0')
        reads_settled(page)  # the page has asked whether a check runs, and been told that one does
        expect(checking.first).to_be_visible()
        expect(left).to_have_count(0)
        shot(page, 'reader-while-checking', full_page=False)
        with transaction(h.app.state.engine, write=True) as db:  # its check fails, and nobody tells the reader's page
            for job in db.scalars(select(m.Job).where(m.Job.workspace_id == w['id'], m.Job.status == 'queued')):
                job.status, job.completed_at, job.error_code = 'failed', m.now(), 'JOB_FAILED'
        expect(left.first).to_be_visible(timeout=25000)
        expect(checking).to_have_count(0)
        shot(page, 'reader-check-failed', full_page=False)
        command(planner, 'workspace.validate', {'reason': 'Checked again'}, w['id'], h.detail(w)['workspace']['revision'])
        expect(left).to_have_count(0)
        expect(checking).to_have_count(0)
    finally:
        context.close()
        other.close()


@pytest.mark.parametrize('look', ['today', 'new'])
def test_a_rota_sent_back_with_must_fixes_shows_no_green_day_until_it_is_checked(h, browser, live_server, look):
    """A return clears the check: no day may show "0/0" or a full bar, and the page says that nobody checked it."""
    from .test_browser_schedule import october, show
    _, w = october(h)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, w['id'])
        row.status, row.submitted_at, row.submitted_fingerprint = 'submitted', m.now(), 'synthetic'
    h.command('approver', 'workspace.reopen', {'reason': 'The open place comes first'}, w['id'], h.detail(w)['workspace']['revision'])
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-14?edit={w['id']}&look={look}")
        head = page.locator('#schedule-view').get_by_role('columnheader', name=re.compile('^14 Oct 2026'))
        expect(head).to_have_accessible_name(re.compile('1 session · not checked yet'))
        expect(head.locator('.wk-bar')).to_have_count(0)
        expect(page.locator('#schedule-view .wk-head')).not_to_contain_text('0/0')
        expect(page.locator('#schedule-view .wk-status')).to_contain_text('Not checked yet')
        shot(page, f'returned-{look}', full_page=False)
        page.locator('.app-footer').get_by_role('button', name=re.compile('^(Needs a check|Check)')).first.click()
        expect(head).to_have_accessible_name(re.compile('1 of 1 places filled'))
        expect(page.locator('#schedule-view .wk-status')).to_have_count(0)
    finally:
        context.close()


def test_needs_cover_on_a_rota_never_checked_keeps_every_session_and_offers_the_check(h, browser, live_server):
    """Nothing is known of a rota no check has read (one just returned): it must not look as if nothing were missing."""
    from .test_browser_new_schedule_export import open_tab
    from .test_browser_new_schedule_layouts import show_new
    from .test_browser_schedule import october, settled
    _, w = october(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, w['id']).validation = None
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show_new(page, f"schedule/week/2026-10-14?edit={w['id']}&look=new")
        open_tab(page, 'Needs cover')
        line = page.locator('#schedule-view .wk-status')
        expect(line).to_contain_text('Not checked yet')
        for shift in h.detail(w)['shifts']:
            expect(page.locator(f'#schedule-view .wk-cell[data-session*="{shift["id"]}"]')).to_be_visible()
        shot(page, 'never-checked-week', full_page=False)
        # A layout without a line of its own gets the same one.
        page.locator('.wb-bar').get_by_role('button', name=re.compile('^View settings')).click()
        page.get_by_role('dialog', name='View settings').get_by_role('radio', name='Board', exact=True).click()
        page.keyboard.press('Escape')
        settled(page)
        expect(line).to_have_count(1)
        expect(line).to_contain_text('Not checked yet')
        shot(page, 'never-checked-board', full_page=False)
        line.get_by_role('button', name='Check rota', exact=True).click()
        expect(line).to_have_count(0)
        with transaction(h.app.state.engine) as db:
            assert db.get(m.Workspace, w['id']).validation
    finally:
        context.close()


@pytest.mark.parametrize('role', ['coordinator', 'approver'])
def test_ready_is_said_only_while_the_last_check_still_holds(h, browser, live_server, role):
    """One question for the footer and the Fix list's first line, in Week, Year (which reads no session) and on the Fix
    list page: a rota just checked is ready on each; once a change's check failed, none says so."""
    first, second = h.seed['people'][:2]
    w = h.lifecycle(h.shift(h.workspace(), people=[first])['workspace'], 'validate')['workspace']
    shift, = h.detail(w)['shifts']
    context, page = sign_in(browser, live_server, role, {'width': 1440, 'height': 900})
    ready, gate = page.locator('.app-footer .health-pill.ok'), page.locator('#main .fix-gate')
    pages = {'week': f"schedule/week/2026-10-04?edit={w['id']}", 'year': f"schedule/year/2026-10-04?edit={w['id']}", 'fix list': f"schedule/issues?draft={w['id']}"}
    try:
        for name, route in pages.items():
            navigate(page, route)
            expect(ready, name).to_have_text(re.compile('^Ready'))
        expect(gate).to_contain_text('Nothing must be fixed')
        if role == 'coordinator':  # their page asks for the next check itself
            return
        worker_up(h)
        edit(h, w, shift, [{**shift['participants'][0], 'person_id': second}])
        with transaction(h.app.state.engine, write=True) as db:  # its check fails; nobody asks for another
            for job in db.scalars(select(m.Job).where(m.Job.workspace_id == w['id'], m.Job.status == 'queued')):
                job.status, job.completed_at, job.error_code, job.revision = 'failed', m.now(), 'JOB_FAILED', job.revision + 1
        page.reload()
        for name, route in reversed(pages.items()):
            navigate(page, route)
            expect(page.locator('.app-footer'), name).to_contain_text(re.compile('check', re.IGNORECASE))
            reads_settled(page)
            expect(ready, name).to_have_count(0)
            expect(page.locator('.app-footer'), name).not_to_contain_text('Ready')
            shot(page, f"{role}-check-failed-{name.replace(' ', '-')}", full_page=False)
            if name == 'fix list':
                expect(gate).not_to_contain_text(re.compile('Nothing must be fixed|places filled'))
    finally:
        context.close()
