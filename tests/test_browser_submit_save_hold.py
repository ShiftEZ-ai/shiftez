"""Real Chromium browser tests for the unified 5-part Submit/Approve/Publish/Merge save-hold & send-boundary design:
- ZERO fixed waits (all redraws verified by DOM replacement / locator assertions).
- P0-1: Global pending counter across shift.update, bulk Undo ('shift.undo_batch'), non-defer saves, and queued saves.
- P0-2: Visible 'Couldn’t confirm whether your last change was saved.' + clickable 'Check the rota' button beside Submit,
        surviving redraws, Home -> back, Fix list, and clearing ONLY after a successful server read.
- P0-3: Session renewal / adopt mid-save converts pending save into unconfirmed with no hanging counter.
- P0-4: Composable hold reasons: after 'Check the rota', Submit stays closed while a server check is still queued (#3996).
- Part E: Honest wording (change unconfirmed, never Submit; 'Waits for the rota check' only when checking) + send boundaries,
          plus Approve, Publish, offline-and-return, and second-tab isolation."""
import re

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from apps.worker.main import process_one
from .test_be18_command_latency import worker_up
from .test_browser import browser, holding, live_server, navigate, reads_settled, reconnect, route_fetch, sign_in, wait_held  # noqa: F401
from .test_browser_check_status_next_editor import FIRST, choose, month, open_editor
from .test_browser_p2_groups import DESKTOP, fork, open_merge, put, real_rota, run_jobs
from .test_browser_save_maybe_stored import closure_awaiting_check, lose_closure, no_receipt_can_be_read

pytestmark = pytest.mark.browser


def _refresh_worker_heartbeat(h):
    """Keep the synthetic worker heartbeat fresh on busy hosts so deferred validation checks stay queued."""
    with transaction(h.app.state.engine, write=True) as db:
        now = m.now()
        db.merge(m.WorkerHeartbeat(worker_id='be18-test-worker', started_at=now, last_seen_at=now))


def _mark_step_for_redraw(submit):
    """Tag the current DOM button node so we can deterministically wait for a redraw to replace it (zero fixed waits)."""
    submit.evaluate("b => { b.dataset.__beforeRedraw = '1'; }")


def _wait_step_redrawn(submit):
    expect(submit).not_to_have_attribute('data-__before-redraw', '1', timeout=15000)


def _assert_step_held_and_blocked(page, step_btn, commands, *, blocked_kind='workspace.submit', expect_tip=None, expect_way_out=False):
    if expect_way_out:
        # The lost save and a view change can each start a refresh of the same bar.
        reads_settled(page, seconds=15)
    expect(step_btn).to_have_attribute('aria-disabled', 'true', timeout=15000)
    expect(step_btn).to_have_attribute('data-save-hold', re.compile(r'.*'), timeout=15000)
    expect(step_btn).to_be_visible(timeout=15000)
    if expect_tip is not None:
        expect(step_btn).to_have_attribute('data-tip', expect_tip, timeout=15000)
    if expect_way_out:
        way_out = page.locator(':is(.planner-bar,.fix-bar) .why-unavailable button.check-rota-btn')
        expect(way_out).to_be_visible(timeout=15000)
        expect(way_out).to_have_text('Check the rota')
    before = commands.count(blocked_kind)
    # A refresh can replace the bar again between a forced click's scroll and hit test. Hover waits
    # for a live, stable pointer target even when aria-disabled. Press once at that point.
    clicks = step_btn.evaluate_handle("""button => {
        const hits = [];
        const record = e => {
            const step = e.target.closest('[data-rota-step][aria-disabled=true][data-save-hold]');
            if (e.isTrusted && step?.isConnected && step.dataset.stepRota === button.dataset.stepRota) hits.push(e);
        };
        addEventListener('click', record, true);
        return () => {
            removeEventListener('click', record, true);
            return hits.map(e => [e.detail, e.defaultPrevented]);
        };
    }""")
    step_btn.hover()
    page.mouse.down()
    page.mouse.up()
    step_btn.press('Enter')
    step_btn.press('Space')
    # One pointer click and two keyboard activations, each cancelled by the held step's guard.
    assert clicks.evaluate('finish => finish()') == [[1, True], [0, True], [0, True]]
    clicks.dispose()
    expect(page.locator('dialog[open]')).to_have_count(0)
    assert commands.count(blocked_kind) == before


def _save_ended(page, save):
    """How the save whose promise the page keeps under this name ended. Aborting a held request only tells the browser; the
    page's hold ends when the page has heard of it, so that is waited for before the page is asked or pressed once."""
    return page.wait_for_function('name => window[name]', arg=save).json_value()


def _trigger_all_four_redraws(page, submit, commands, *, expect_tip=None, expect_way_out=False):
    """Run Search, view switch, period switch, and filter change with event/DOM-driven waits (zero wait_for_timeout)."""
    # 1. Search (typing in Search sessions replaces the planner bar on redraw).
    search = page.get_by_label('Search sessions', exact=True)
    _mark_step_for_redraw(submit)
    search.fill('Synthetic')
    _wait_step_redrawn(submit)
    _assert_step_held_and_blocked(page, submit, commands, expect_tip=expect_tip, expect_way_out=expect_way_out)
    _mark_step_for_redraw(submit)
    search.fill('')
    _wait_step_redrawn(submit)

    # 2. View switch (Month -> People -> Week -> Month).
    page.locator('#schedule-view').click(position={'x': 4, 'y': 4})
    _mark_step_for_redraw(submit)
    page.keyboard.press('p')
    expect(page.get_by_label('Search people', exact=True)).to_be_visible(timeout=15000)
    _wait_step_redrawn(submit)
    _assert_step_held_and_blocked(page, submit, commands, expect_tip=expect_tip, expect_way_out=expect_way_out)

    if expect_way_out:
        # #6333: a refresh can replace Submit a second time while People stays open.
        with holding(page) as held:
            held.hold('**/api/pulse')
            reconnect(page)
            wait_held(page, held['**/api/pulse'], seconds=15)
            _mark_step_for_redraw(submit)
            held.release('**/api/pulse')
            _wait_step_redrawn(submit)
        expect(page.get_by_label('Search people', exact=True)).to_be_visible()
        expect(submit).to_have_attribute('data-step-holds', re.compile(r'\bchecking\b'))
        expect(submit).to_have_attribute('data-step-holds', re.compile(r'\bunconfirmed\b'))
        _assert_step_held_and_blocked(page, submit, commands, expect_tip=expect_tip, expect_way_out=True)

    page.locator('#schedule-view').click(position={'x': 4, 'y': 4})
    _mark_step_for_redraw(submit)
    page.keyboard.press('w')
    expect(page.get_by_label('Search sessions', exact=True)).to_be_visible(timeout=15000)
    _wait_step_redrawn(submit)
    _assert_step_held_and_blocked(page, submit, commands, expect_tip=expect_tip, expect_way_out=expect_way_out)

    page.locator('#schedule-view').click(position={'x': 4, 'y': 4})
    _mark_step_for_redraw(submit)
    page.keyboard.press('m')
    expect(page.locator('#schedule-view')).to_be_visible(timeout=15000)
    _wait_step_redrawn(submit)
    _assert_step_held_and_blocked(page, submit, commands, expect_tip=expect_tip, expect_way_out=expect_way_out)

    # 3. Period switch (Next / Previous in .wk-nav).
    nav = page.locator('.wk-nav')
    _mark_step_for_redraw(submit)
    nav.get_by_role('button', name=re.compile(r'^Next\b')).click()
    _wait_step_redrawn(submit)
    _assert_step_held_and_blocked(page, submit, commands, expect_tip=expect_tip, expect_way_out=expect_way_out)

    _mark_step_for_redraw(submit)
    nav.get_by_role('button', name=re.compile(r'^Previous\b')).click()
    _wait_step_redrawn(submit)
    _assert_step_held_and_blocked(page, submit, commands, expect_tip=expect_tip, expect_way_out=expect_way_out)

    # 4. Filter change (toggle "only sessions with open places" on and off): a box in the Filter's popover, a chip in the
    #    settings panel of the new look, which stays open meanwhile.
    flt = page.locator('.planner-toolbar').get_by_role('button', name=re.compile(r'^Filter\b'))
    flt.click()
    chip = page.locator('.wb-panel').get_by_role('button', name='Open places', exact=True)
    box = page.locator('.popover').get_by_label('Only sessions with open places', exact=True)
    expect(chip.or_(box)).to_be_visible(timeout=15000)
    in_panel = chip.is_visible()
    _mark_step_for_redraw(submit)
    chip.click() if in_panel else box.check()
    _wait_step_redrawn(submit)
    _assert_step_held_and_blocked(page, submit, commands, expect_tip=expect_tip, expect_way_out=expect_way_out)

    if not in_panel:
        flt.click()
    _mark_step_for_redraw(submit)
    chip.click() if in_panel else box.uncheck()
    _wait_step_redrawn(submit)
    page.keyboard.press('Escape')
    _assert_step_held_and_blocked(page, submit, commands, expect_tip=expect_tip, expect_way_out=expect_way_out)


@pytest.mark.both_looks
def test_redraws_during_in_flight_save_keep_submit_held_and_block_mouse_and_keyboard(browser, live_server, h):
    """Hold shift.update reply, trigger Search, view switch, period switch, and filter change.
    Submit stays held across every redraw, blocks mouse & keyboard, and submits with the new supervisor once confirmed."""
    w, (first, _, _), names = month(h, 12)
    worker_up(h)
    h.live_worker = True
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 1000},
                            route=f"schedule/month/{FIRST}?edit={w['id']}")
    commands, held = [], []
    page.on('request', lambda r: commands.append(r.post_data_json['kind']) if r.url.endswith('/api/commands') else None)

    def hold_save(route):
        if route.request.post_data_json.get('kind') == 'shift.update':
            held.append(route)
        else:
            route.continue_()

    try:
        page.locator('#schedule-view :is(.team-box,.wl-line)').first.wait_for()
        submit = page.locator('.rota-decisions [data-rota-step]')
        expect(submit).to_be_visible()
        expect(submit).not_to_have_attribute('aria-disabled', 'true')

        box = open_editor(page, first)
        choose(page, box, names[first[2]])
        page.route('**/api/commands', hold_save)
        page.get_by_role('button', name='Save draft session', exact=True).click()
        wait_held(page, held)
        expect(page.locator('#save-state')).to_contain_text('Saving…')

        _assert_step_held_and_blocked(page, submit, commands, expect_tip=re.compile(r'^Waits for the rota check'))

        # #4591: a same-day session edit parks its editor immediately on Save.
        expect(page.locator('.dock-panel')).to_have_count(0)
        _trigger_all_four_redraws(page, submit, commands, expect_tip=re.compile(r'^Waits for the rota check'))
        assert 'workspace.submit' not in commands

        _refresh_worker_heartbeat(h)
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.post_data_json['kind'] == 'shift.update') as ans:
            held.pop().continue_()
        page.unroute('**/api/commands', hold_save)
        assert ans.value.ok
        while process_one(h.app.state.engine):
            pass
        expect(submit).not_to_have_attribute('aria-disabled', 'true', timeout=20000)

        submit.click()
        dlg = page.locator('dialog[open]')
        expect(dlg).to_be_visible(timeout=15000)
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.post_data_json['kind'] == 'workspace.submit') as sub:
            dlg.get_by_role('button', name='Submit for review', exact=True).click()
        assert sub.value.ok
        detail = h.detail(w)
        assert detail['workspace']['status'] == 'submitted'
        edited = next(s for s in detail['shifts'] if s['id'] == first[0])
        trainee_seat = next(p for p in edited['participants'] if p['person_id'] == first[1])
        assert trainee_seat['supervisor_person_id'] == first[2]
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.both_looks
def test_unconfirmed_save_shows_way_out_survives_home_and_keeps_checking_hold_after_reconcile(browser, live_server, h):
    """P0-2 + P0-4 in real Chromium:
    - Server commits shift.update (queuing its check) while reply drops -> SAVE_UNCONFIRMED.
    - Visible 'Couldn’t confirm whether your last change was saved.' + clickable 'Check the rota' button appears right
      beside Submit, survives all 4 redraws, survives Home -> back, and appears on Fix list.
    - Clicking 'Check the rota' reads THAT rota and clears 'unconfirmed' ONLY, leaving Submit CLOSED under 'checking'
      while the server check is still queued (#3996), then unlocks once the check finishes."""
    w, (first, _, _), names = month(h, 12)
    worker_up(h)
    h.live_worker = True
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 1000},
                            route=f"schedule/month/{FIRST}?edit={w['id']}")
    commands, held = [], []
    page.on('request', lambda r: commands.append(r.post_data_json['kind']) if r.url.endswith('/api/commands') else None)

    def intercept_save(route):
        if route.request.post_data_json.get('kind') == 'shift.update':
            held.append(route)
        else:
            route.continue_()

    try:
        page.clock.install()
        no_receipt_can_be_read(page)
        page.locator('#schedule-view :is(.team-box,.wl-line)').first.wait_for()
        submit = page.locator('.rota-decisions [data-rota-step]')
        expect(submit).not_to_have_attribute('aria-disabled', 'true')

        box = open_editor(page, first)
        choose(page, box, names[first[2]])
        page.route('**/api/commands', intercept_save)
        page.get_by_role('button', name='Save draft session', exact=True).click()
        wait_held(page, held, count=1)

        # Let the server commit the edit (queuing its validation check), then abort the response to reach SAVE_UNCONFIRMED.
        _refresh_worker_heartbeat(h)
        committed_at = m.now().isoformat()
        committed = route_fetch(held[0])
        assert committed.ok
        assert h.detail(w)['workspace']['validation_current'] is False
        held[0].abort('failed')
        expect(page.locator('#save-state')).to_contain_text('Checking whether it saved', timeout=15000)
        page.clock.fast_forward(1500)
        wait_held(page, held, count=2)
        page.clock.set_system_time(page.evaluate('new Date(Date.now() + 181_000).toISOString()'))
        held[1].abort('failed')
        page.unroute('**/api/commands', intercept_save)

        expect(page.locator('#save-state')).to_contain_text('Couldn’t confirm', timeout=15000)
        # Restore browser wall clock to the commit instant so the queued check never ages into synchronous takeover under load.
        page.clock.set_system_time(committed_at)
        unconfirmed_tip = re.compile(r'^Couldn’t confirm whether your last change was saved')
        _assert_step_held_and_blocked(page, submit, commands, expect_tip=unconfirmed_tip, expect_way_out=True)

        # #4591: the same-day edit already parked its editor on Save; verify visible way-out survives all 4 redraws.
        expect(page.locator('.dock-panel')).to_have_count(0)
        _trigger_all_four_redraws(page, submit, commands, expect_tip=unconfirmed_tip, expect_way_out=True)

        # P0-2: Navigate Home -> back to Schedule: Submit STILL held AND 'Check the rota' STILL visible beside Submit!
        _refresh_worker_heartbeat(h)
        page.clock.set_system_time(committed_at)
        navigate(page, 'home')
        expect(page.locator('#save-state')).to_contain_text('Couldn’t confirm', timeout=15000)
        navigate(page, f"schedule/month/{FIRST}?edit={w['id']}")
        _assert_step_held_and_blocked(page, submit, commands, expect_tip=unconfirmed_tip, expect_way_out=True)

        # Offline and return: unconfirmed hold and visible 'Check the rota' survive reconnect pulse!
        context.set_offline(True)
        page.evaluate("() => window.dispatchEvent(new Event('offline'))")
        _assert_step_held_and_blocked(page, submit, commands, expect_tip=unconfirmed_tip, expect_way_out=True)
        # Coming back online draws the bar again, once: the press is for the button drawn then, not the one it replaces.
        _mark_step_for_redraw(submit)
        context.set_offline(False)
        page.evaluate("() => window.dispatchEvent(new Event('online'))")
        _wait_step_redrawn(submit)
        _assert_step_held_and_blocked(page, submit, commands, expect_tip=unconfirmed_tip, expect_way_out=True)

        # Fix list bar also shows Submit held + visible 'Check the rota' button.
        _refresh_worker_heartbeat(h)
        page.clock.set_system_time(committed_at)
        navigate(page, f"schedule/issues?draft={w['id']}")
        fix_submit = page.locator('.fix-bar [data-rota-step]')
        expect(fix_submit).to_be_visible(timeout=15000)
        _assert_step_held_and_blocked(page, fix_submit, commands, expect_tip=unconfirmed_tip, expect_way_out=True)
        assert 'workspace.submit' not in commands

        # P0-4: Back on Schedule, click visible 'Check the rota' while the server's check is STILL queued (#3996)!
        _refresh_worker_heartbeat(h)
        page.clock.set_system_time(committed_at)
        navigate(page, f"schedule/month/{FIRST}?edit={w['id']}")
        assert h.detail(w)['workspace']['validation_current'] is False
        way_out = page.locator('.planner-bar .why-unavailable button.check-rota-btn')
        expect(way_out).to_be_visible(timeout=15000)
        way_out.click()
        # Unconfirmed clears, way-out disappears, AND Submit MUST STAY CLOSED under 'checking' (check still queued!).
        expect(way_out).to_have_count(0, timeout=15000)
        expect(page.locator('#save-state')).not_to_contain_text('Couldn’t confirm')
        expect(submit).to_have_attribute('aria-disabled', 'true', timeout=15000)
        expect(submit).to_have_attribute('data-step-holds', re.compile(r'\bchecking\b'))
        expect(submit).to_have_attribute('data-tip', re.compile(r'^Waits for the rota check'))

        # Now process the queued check -> Submit opens cleanly!
        while process_one(h.app.state.engine):
            pass
        expect(submit).not_to_have_attribute('aria-disabled', 'true', timeout=20000)
        assert commands.count('shift.update') == 2  # the original save and its lost-answer replay only
        assert 'workspace.submit' not in commands
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.both_looks
def test_a_save_found_by_its_receipt_keeps_submit_closed_until_its_queued_check_ends(browser, live_server, h):
    """The doubt ends by itself while another session's panel is open, which holds back the redraw of the bar. The
    rota check that the save queued has not run: Submit goes on waiting for it (#3996)."""
    w, (first, second, _), names = month(h, 12)
    worker_up(h)
    h.live_worker = True
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 1000},
                            route=f"schedule/month/{FIRST}?edit={w['id']}")
    held, over = [], []

    def hold(route):
        if route.request.post_data_json.get('kind') == 'shift.update' and not over:
            held.append(route)
        else:
            route.continue_()

    try:
        page.locator('#schedule-view :is(.team-box,.wl-line)').first.wait_for()
        submit = page.locator('.rota-decisions [data-rota-step]')
        expect(submit).not_to_have_attribute('aria-disabled', 'true')
        box = open_editor(page, first)
        choose(page, box, names[first[2]])
        dock = page.locator('.dock-panel')
        page.route('**/api/commands', hold)
        began = page.evaluate('Date.now()')
        page.get_by_role('button', name='Save draft session', exact=True).click()
        wait_held(page, held, count=1)
        expect(dock).to_have_count(0)
        # Open the next session's panel while the first save is still in flight so a dock panel stays open as the receipt resolves.
        open_editor(page, second)
        expect(dock).to_have_count(1)
        _refresh_worker_heartbeat(h)
        answer = route_fetch(held[0])
        assert answer.ok, answer.text()
        key = held[0].request.headers['idempotency-key']
        held[0].abort('failed')
        expect(page.locator('#save-state')).to_contain_text('Checking whether it saved', timeout=15000)
        page.clock.fast_forward(1500)
        wait_held(page, held, count=2)
        assert held[1].request.headers['idempotency-key'] == key
        page.clock.set_system_time(began + 181_000)
        held[1].abort('failed')
        expect(page.locator('#toast-tray .toast').filter(has_text='Couldn’t confirm')).to_be_visible(timeout=15000)
        over.append(True)
        page.clock.set_system_time(began + 5_000)
        expect(page.locator('#save-state')).to_contain_text('Saved', timeout=15000)
        _refresh_worker_heartbeat(h)
        assert h.detail(w)['workspace']['validation_current'] is False
        expect(dock).to_have_count(1)
        expect(submit).to_have_attribute('data-step-holds', 'checking')
        expect(submit).to_have_attribute('aria-disabled', 'true')
        expect(submit).to_have_attribute('data-tip', re.compile(r'^Waits for the rota check'))
        while process_one(h.app.state.engine):
            pass
        dock.get_by_role('button', name='Cancel', exact=True).click()
        discard = dock.get_by_role('button', name='Discard changes', exact=True)
        if discard.is_visible():
            discard.click()
        expect(submit).not_to_have_attribute('aria-disabled', 'true', timeout=20000)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.both_looks
def test_bulk_undo_non_defer_and_new_session_mid_save_in_chromium(browser, live_server, h):
    """P0-1 + P0-3 + Part E in real Chromium:
    1. bulk.apply Undo of 'Add sessions' ('shift.undo_batch', no workspace_id in payload) holds Submit with
       'Wait until your change finishes saving.' (NEVER 'Waits for the rota check') across Search redraw.
    2. New session (probeSession().adopt()) mid-save converts pending save to unconfirmed with visible 'Check the rota',
       does NOT hang on 'Waits for the rota check · 0:00', and clears cleanly when 'Check the rota' is clicked."""
    w, _, _ = month(h, 12)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 1000},
                            route=f"schedule/month/{FIRST}?edit={w['id']}")
    commands, held = [], []
    page.on('request', lambda r: commands.append(r.post_data_json['kind']) if r.url.endswith('/api/commands') else None)

    try:
        page.locator('#schedule-view :is(.team-box,.wl-line)').first.wait_for()
        submit = page.locator('.rota-decisions [data-rota-step]')
        expect(submit).not_to_have_attribute('aria-disabled', 'true')

        # 1. P0-1: Hold a bulk.apply carrying shift.undo_batch (no workspace_id in payload).
        page.route('**/api/commands', lambda route: held.append(route)
                   if route.request.post_data_json.get('kind') == 'bulk.apply' else route.continue_())
        page.evaluate("""() => {
          window.__bulkUndo = window.importBundle('api.js').then(m =>
            m.command('bulk.apply', {items: [{item_kind: 'shift.undo_batch', target_id: 's1', payload: {reason: 'Add sessions'}}], reason: 'Undo: Add sessions'}).catch(() => null));
        }""")
        wait_held(page, held)
        expect(submit).to_have_attribute('aria-disabled', 'true', timeout=15000)
        expect(submit).to_have_attribute('data-tip', 'Wait until your change finishes saving.')
        # Redraw via Search keeps it held with honest saving wording (never 'Waits for the rota check').
        search = page.get_by_label('Search sessions', exact=True)
        _mark_step_for_redraw(submit)
        search.fill('Synthetic')
        _wait_step_redrawn(submit)
        _assert_step_held_and_blocked(page, submit, commands, expect_tip='Wait until your change finishes saving.')
        _mark_step_for_redraw(submit)
        search.fill('')
        _wait_step_redrawn(submit)
        held.pop().fulfill(status=200, json={'items': []})
        page.unroute('**/api/commands')
        expect(submit).not_to_have_attribute('aria-disabled', 'true', timeout=15000)

        # 2. P0-3: New session mid-save converts pending save to unconfirmed without hanging counters!
        page.route('**/api/commands', lambda route: held.append(route)
                   if route.request.post_data_json.get('kind') == 'workspace.context' else route.continue_())
        page.evaluate("""([id, rev]) => {
          window.__sessSave = window.importBundle('api.js').then(m =>
            m.command('workspace.context', {context_draft_id: null, reason: 'mid-session'}, id, rev).catch(e => e.code));
        }""", [w['id'], w['revision']])
        wait_held(page, held)
        expect(submit).to_have_attribute('aria-disabled', 'true', timeout=15000)

        # Adopt a renewed session mid-save, then end the old save request.
        page.evaluate("() => window.importBundle('api.js').then(async m => (await m.probeSession()).adopt())")
        held.pop().abort('failed')
        page.unroute('**/api/commands')
        assert _save_ended(page, '__sessSave') == 'SESSION_CHANGED'

        # Must NOT hang on 'Saving…' or 'Waits for the rota check · 0:00'; must show unconfirmed + 'Check the rota'.
        assert page.evaluate("() => window.importBundle('api.js').then(m => m.ownSavingNow())") is False
        _assert_step_held_and_blocked(
            page, submit, commands,
            expect_tip=re.compile(r'^Couldn’t confirm whether your last change was saved'),
            expect_way_out=True,
        )
        # Clicking 'Check the rota' reconciles cleanly and opens Submit.
        page.locator('.planner-bar .why-unavailable button.check-rota-btn').click()
        expect(submit).not_to_have_attribute('aria-disabled', 'true', timeout=15000)
        assert 'workspace.submit' not in commands
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.both_looks
def test_save_starting_mid_submit_read_and_while_dialog_open_refuses_with_change_wording(browser, live_server, h):
    """Mid-read save stops Submit before dialog opens; save/unconfirmed while dialog is open refuses confirm
    with honest wording naming the last change (never claiming Submit itself was unconfirmed)."""
    w, _, _ = month(h, 12)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 1000},
                            route=f"schedule/month/{FIRST}?edit={w['id']}")
    commands, held_overlaps, held_saves = [], [], []
    page.on('request', lambda r: commands.append(r.post_data_json['kind']) if r.url.endswith('/api/commands') else None)

    try:
        page.locator('#schedule-view :is(.team-box,.wl-line)').first.wait_for()
        submit = page.locator('.rota-decisions [data-rota-step]')
        expect(submit).not_to_have_attribute('aria-disabled', 'true')

        # 1. Hold /api/schedule/overlaps while opening Submit, then start an own save mid-read.
        overlaps_pat = re.compile(rf'.*/api/schedule/overlaps\?workspace_id={re.escape(w["id"])}\b.*')
        page.route(overlaps_pat, lambda route: held_overlaps.append(route))
        page.route('**/api/commands', lambda route: held_saves.append(route)
                   if route.request.post_data_json.get('kind') == 'workspace.context' else route.continue_())
        submit.click()
        wait_held(page, held_overlaps)

        page.evaluate("""([id, rev]) => {
          window.__midSave = window.importBundle('api.js').then(m =>
            m.command('workspace.context', {context_draft_id: null, reason: 'mid-read save'}, id, rev).catch(() => null));
        }""", [w['id'], w['revision']])
        wait_held(page, held_saves)

        held_overlaps.pop().continue_()
        page.unroute(overlaps_pat)
        expect(page.locator('#toast-tray .toast')).to_contain_text('Wait until your change finishes saving', timeout=15000)
        expect(page.locator('dialog[open]')).to_have_count(0)
        assert 'workspace.submit' not in commands

        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.post_data_json['kind'] == 'workspace.context'):
            held_saves.pop().continue_()
        expect(submit).not_to_have_attribute('aria-disabled', 'true', timeout=15000)

        # 2. Open Submit dialog cleanly, then start an own save while dialog is open -> confirm refuses cleanly.
        submit.click()
        dlg = page.locator('dialog[open]')
        expect(dlg).to_be_visible(timeout=15000)
        rev_now = h.detail(w)['workspace']['revision']
        page.evaluate("""([id, rev]) => {
          window.__dialogSave = window.importBundle('api.js').then(m =>
            m.command('workspace.context', {context_draft_id: null, reason: 'save while dialog open'}, id, rev).catch(e => e.code));
        }""", [w['id'], rev_now])
        wait_held(page, held_saves)

        confirm_btn = dlg.get_by_role('button', name='Submit for review', exact=True)
        confirm_btn.click()
        expect(dlg.locator('[aria-live="assertive"]')).to_contain_text('Wait until your change finishes saving', timeout=15000)
        confirm_btn.focus()
        page.keyboard.press('Enter')

        # 3. Convert that held save to unconfirmed via session adopt while dialog is still open -> dialog says CHANGE is unconfirmed!
        page.evaluate("() => window.importBundle('api.js').then(async m => (await m.probeSession()).adopt())")
        held_saves.pop().abort('failed')
        assert _save_ended(page, '__dialogSave') == 'SESSION_CHANGED'
        confirm_btn.click()
        expect(dlg.locator('[aria-live="assertive"]')).to_contain_text('Couldn’t confirm whether your last change was saved', timeout=15000)
        assert 'workspace.submit' not in commands
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.both_looks
def test_approve_publish_and_second_tab_isolation(browser, live_server, h):
    """Approve (submitted rota) and Publish (approved rota) stay held across Search redraws with honest
    saving wording (never 'Waits for the rota check'), block mouse & keyboard, and a second tab stays isolated."""
    w = h.shift(h.workspace('Synthetic Review'))['workspace']
    w = h.lifecycle(h.refresh_draft_baseline(w), 'validate')['workspace']
    w = h.lifecycle(w, 'submit')['workspace']

    # --- Submitted rota: approver sees "Approve rota" (plus second tab open on same rota) ---
    context, page = sign_in(browser, live_server, 'approver', viewport={'width': 1440, 'height': 1000},
                            route=f"schedule/week/{w['starts_on']}?edit={w['id']}")
    tab2 = context.new_page()
    tab2.goto(f"{live_server}/#schedule/week/{w['starts_on']}?edit={w['id']}")
    commands, held = [], []
    page.on('request', lambda r: commands.append(r.post_data_json['kind']) if r.url.endswith('/api/commands') else None)
    try:
        approve_btn = page.locator('.rota-decisions [data-rota-step]')
        expect(approve_btn).to_have_text('Approve rota', timeout=15000)
        expect(tab2.locator('.rota-decisions [data-rota-step]')).to_have_text('Approve rota', timeout=15000)

        page.route('**/api/commands', lambda route: held.append(route)
                   if route.request.post_data_json.get('kind') == 'workspace.context' else route.continue_())
        page.evaluate("""([id, rev]) => {
          window.__appSave = window.importBundle('api.js').then(m =>
            m.command('workspace.context', {context_draft_id: null, reason: 'in-flight'}, id, rev).catch(() => null));
        }""", [w['id'], w['revision']])
        wait_held(page, held)

        expect(approve_btn).to_have_attribute('aria-disabled', 'true', timeout=15000)
        expect(approve_btn).to_have_attribute('data-tip', 'Wait until your change finishes saving.')
        expect(tab2.locator('.rota-decisions [data-rota-step]')).not_to_have_attribute('aria-disabled', 'true')
        search = page.get_by_label('Search sessions', exact=True)
        _mark_step_for_redraw(approve_btn)
        search.fill('Synthetic')
        _wait_step_redrawn(approve_btn)
        _assert_step_held_and_blocked(
            page, approve_btn, commands,
            blocked_kind='workspace.approve',
            expect_tip='Wait until your change finishes saving.',
        )
        held.pop().abort('failed')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        tab2.close()
        context.close()

    # --- Approved rota: coordinator sees "Publish…" ---
    w = h.lifecycle(w, 'approve', role='approver')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 1000},
                            route=f"schedule/week/{w['starts_on']}?edit={w['id']}")
    commands, held = [], []
    page.on('request', lambda r: commands.append(r.post_data_json['kind']) if r.url.endswith('/api/commands') else None)
    try:
        publish_btn = page.locator('.rota-decisions [data-rota-step]')
        expect(publish_btn).to_contain_text('Publish', timeout=15000)

        page.route('**/api/commands', lambda route: held.append(route)
                   if route.request.post_data_json.get('kind') == 'workspace.context' else route.continue_())
        page.evaluate("""([id, rev]) => {
          window.__pubSave = window.importBundle('api.js').then(m =>
            m.command('workspace.context', {context_draft_id: null, reason: 'in-flight'}, id, rev).catch(() => null));
        }""", [w['id'], w['revision']])
        wait_held(page, held)

        expect(publish_btn).to_have_attribute('aria-disabled', 'true', timeout=15000)
        expect(publish_btn).to_have_attribute('data-tip', 'Wait until your change finishes saving.')
        search = page.get_by_label('Search sessions', exact=True)
        _mark_step_for_redraw(publish_btn)
        search.fill('Synthetic')
        _wait_step_redrawn(publish_btn)
        _assert_step_held_and_blocked(
            page, publish_btn, commands,
            blocked_kind='workspace.publish',
            expect_tip='Wait until your change finishes saving.',
        )
        held.pop().abort('failed')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.parametrize('lost', ['a save of an unknown rota', 'a closure of this rota'])
def test_read_answered_before_a_lost_save_keeps_submit_held(browser, live_server, h, lost):
    """Check the rota reads the rota; the server answers, but the reply is still on its way when another save ends
    unconfirmed. That older answer never opens Submit; the next check does. A later refused save is said in the footer."""
    w, _, _ = month(h, 12)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 1000},
                            route=f"schedule/month/{FIRST}?edit={w['id']}")
    rota_read = re.compile(rf".*/api/workspaces/{re.escape(w['id'])}\?.*")
    send = """([kind, payload]) => window.importBundle('api.js').then(m => m.command(kind, payload, undefined, 1).catch(e => e.code))"""
    answers = {'availability.record': (422, 'SAVE_UNCONFIRMED'), 'shift.action': (422, 'INVALID')}

    def answer(route):
        status, code = answers.get(route.request.post_data_json.get('kind'), (0, ''))
        if status:
            route.fulfill(status=status, json={'error': {'code': code, 'message': 'Synthetic answer'}})
        else:
            route.continue_()

    try:
        page.locator('#schedule-view :is(.team-box,.wl-line)').first.wait_for()
        submit = page.locator('.rota-decisions [data-rota-step]')
        way_out = page.locator('.planner-bar .why-unavailable button.check-rota-btn')
        expect(submit).not_to_have_attribute('aria-disabled', 'true')
        page.route('**/api/commands', answer)
        keys = closure_awaiting_check(page, w)
        expect(way_out).to_be_visible()

        held, delivering = [], []

        def hold_answer(route):
            if route.request.method != 'GET':
                return route.fallback()
            answered = route_fetch(route)
            if delivering:
                return route.fulfill(response=answered)
            held.append((route, answered))

        page.route(rota_read, hold_answer)
        page.evaluate("""() => {
            window.__rotaChecks = 0;
            addEventListener('rota-unconfirmed-read', () => window.__rotaChecks++);
        }""")
        way_out.focus()
        page.keyboard.press('Enter')
        wait_held(page, held)
        if lost.startswith('a closure'):
            assert lose_closure(page, w) == 'SAVE_UNCONFIRMED'
        else:
            assert page.evaluate(send, ['availability.record', {'person_id': 'synthetic'}]) == 'SAVE_UNCONFIRMED'
        way_out.evaluate("b => { b.dataset.__beforeRedraw = '1'; }")
        delivering.append(True)
        for route, answered in held:
            route.fulfill(response=answered)
        page.wait_for_function('() => window.__rotaChecks === 1')
        expect(page.locator('[data-__before-redraw]')).to_have_count(0, timeout=15000)
        expect(way_out).to_be_visible()
        expect(submit).to_have_attribute('aria-disabled', 'true')

        # The closure receipt can open Submit before the check's whole-rota read returns.
        # Deliver that read after the next refusal and verify both sides of its completion.
        whole = f"**/api/workspaces/{w['id']}?view=schedule"
        footer = page.locator('#save-state')
        with holding(page) as pending:
            if lost.startswith('a closure'):
                pending.hold(whole)
            way_out.focus()
            page.keyboard.press('Enter')
            expect(submit).not_to_have_attribute('aria-disabled', 'true', timeout=15000)
            assert len(keys) == 1
            assert page.evaluate(send, ['shift.action', {'workspace_id': w['id']}]) == 'INVALID'
            expect(footer).to_contain_text('Not saved')
            if lost.startswith('a closure'):
                wait_held(page, pending[whole])
                pending.release(whole)
                page.wait_for_function('() => window.__rotaChecks === 2')
                expect(footer).to_contain_text('Not saved')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.parametrize('end', ['cancelled', 'succeeded', 'reloaded'])
def test_merge_with_its_panel_closed_holds_submit_with_cancel_beside_it(browser, live_server, h, end):
    """The worker is down and the merge panel closed: Submit says the drafts are being merged, with Cancel merge beside
    it by keyboard, also after another page. The hold ends when the job has ended, and a reload holds nothing."""
    rota, _, _ = real_rota(h)
    draft = fork(h, rota)
    draft = put(h, draft, h.detail(draft)['shifts'][0], [h.seed['people'][0]])
    run_jobs(h)
    context, page = sign_in(browser, live_server, 'coordinator', DESKTOP, route=f"planner/{draft['id']}")
    on_rota = f"schedule/week/2026-10-04?edit={rota['id']}"
    try:
        panel = open_merge(page, draft, h, navigate_to_draft=False)
        panel.get_by_role('button', name=re.compile(r'^Merge \d+ change')).click()
        expect(panel.locator('.merge-foot')).to_contain_text('Waiting to start', timeout=20000)
        panel.get_by_role('button', name=re.compile('^Close')).first.click()
        expect(page.locator('.merge-panel')).to_have_count(0)

        navigate(page, on_rota)
        submit = page.locator('.rota-decisions [data-rota-step]')
        cancel = page.locator('.planner-bar .why-unavailable').get_by_role('button', name='Cancel merge', exact=True)
        for _ in range(2):
            expect(submit).to_have_attribute('data-tip', 'Drafts are being merged.', timeout=20000)
            expect(submit).to_have_attribute('aria-disabled', 'true')
            expect(cancel).to_be_visible()
            navigate(page, 'home')
            navigate(page, on_rota)
        expect(cancel).to_be_visible(timeout=20000)

        if end == 'reloaded':
            page.reload()
            expect(submit).to_be_visible(timeout=20000)
            expect(cancel).to_have_count(0)
        elif end == 'cancelled':
            cancel.focus()
            # A repaint of the holds leaves the focus where it is.
            page.evaluate("() => window.dispatchEvent(new CustomEvent('rota-save-checking', {detail: {kind: 'shift.update'}}))")
            expect(cancel).to_be_focused()
            page.keyboard.press('Enter')
            expect(page.locator('#toast-tray')).to_contain_text('The merge was cancelled. Nothing changed.', timeout=20000)
            assert h.detail(draft)['workspace']['archived_at'] is None
        else:
            run_jobs(h)
            expect(page.locator('#toast-tray')).to_contain_text(f"merged into {rota['name']}", timeout=20000)
            assert f"edit={rota['id']}" in page.url
            assert h.detail(draft)['workspace']['archived_at']
        expect(cancel).to_have_count(0, timeout=20000)
        expect(submit).not_to_have_attribute('data-step-holds', re.compile('saving'), timeout=20000)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.both_looks
def test_undo_and_redo_under_way_hold_submit(browser, live_server, h):
    """The top bar's Undo and its message's Redo, each with a held reply: Submit waits for them and sends nothing."""
    w = h.shift(h.workspace('Synthetic rota'))['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 1000},
                            route=f"schedule/week/2026-10-04?edit={w['id']}")
    commands, held = [], []

    def hold(route):
        kind = route.request.post_data_json.get('kind')
        commands.append(kind)
        if kind in ('workspace.undo', 'workspace.redo'):
            held.append(route)
        else:
            route.continue_()

    try:
        submit = page.locator('.rota-decisions [data-rota-step]')
        expect(submit).to_be_visible(timeout=20000)
        page.route('**/api/commands', hold)
        for press, sessions in ((page.locator('.planner-bar').get_by_role('button', name=re.compile('^Undo last edit')), 0),
                                (page.locator('#toast-tray').get_by_role('button', name='Redo', exact=True), 1)):
            # The page reads the rota again after the Undo, and then draws the bar anew: Submit is pressed after that redraw,
            # not during it.
            reads_settled(page)
            press.click()
            wait_held(page, held)
            _assert_step_held_and_blocked(page, submit, commands)
            held.pop().continue_()
            expect(submit).not_to_have_attribute('data-step-holds', re.compile('saving'), timeout=20000)
            assert len(h.detail(w)['shifts']) == sessions
        assert commands.count('workspace.undo') == commands.count('workspace.redo') == 1
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
