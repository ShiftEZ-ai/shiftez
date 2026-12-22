"""Actual permitted-browser operator pagination/filter/retry, not a DOM simulation."""
from datetime import timedelta
import re
import pytest
from playwright.sync_api import expect
from apps.api.db import transaction
from apps.api import models as m
from .test_operations_observability import outbox, NOW
from .test_browser import browser, condition, holding, live_server, sign_in, navigate, save_dialog, wait_held
from .test_browser_operations_history_query import caption

pytestmark = pytest.mark.browser


def part(page, name):
    """One card of the service: Worker, Notifications, Scheduling jobs or Imports."""
    return page.locator('.ops-tile').filter(has=page.get_by_role('heading', name=name, exact=True))


def test_auditor_sees_deployment_wide_worker_configuration(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'auditor')
    try:
        navigate(page, 'system/operations')
        worker, limits = part(page, 'Worker'), h.settings
        expect(worker.get_by_text('Limits are shared by all departments.', exact=True)).to_be_visible()
        expect(worker.locator('dt')).to_have_text(['Short jobs', 'Long solves', 'Processor limit'])
        expect(worker.locator('dd')).to_have_text([f'0 of {limits.worker_interactive_slots} in use', f'0 of {limits.worker_long_solve_slots} in use',
                                                   re.compile(rf'^{limits.worker_cpu_cap} cores?$')])
    finally:
        context.close()


def test_operator_can_find_old_failed_event_and_retry_from_ui(browser, live_server, h):
    with transaction(h.app.state.engine, write=True) as db:
        for _ in range(105): outbox(db, h.seed["department_id"], "available_in_app")
        outbox(db, h.seed["department_id"], "failed", created=NOW-timedelta(days=1))
    context, page = sign_in(browser, live_server, "operator")
    errors = []; page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        navigate(page,"system/operations")
        # The page says what is wrong and what to do about it before any table.
        expect(page.locator('.ops-head')).to_contain_text('1 notification failed: retry below')
        expect(part(page, 'Notifications').locator('.ops-state')).to_have_text(['105available in app', '1failed'])
        page.get_by_role("button", name="Next events", exact=True).click()
        caption(page, "Showing 101–106 of 106")
        # One way to filter: the table's own State filter, sent to the server so older pages are searched too.
        expect(page.get_by_label("Outbox state", exact=True)).to_have_count(0)
        page.get_by_role("button", name="Filter", exact=True).click()
        from .test_browser import condition
        condition(page.locator(".dt-pop"), "State", ["failed"])
        page.keyboard.press("Escape")
        caption(page, "Showing 1–1 of 1")
        page.get_by_role("button", name="Retry", exact=True).click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_label("Reason", exact=True).fill("Explicit fictional operator retry")
        save_dialog(dialog, "Confirm")
        caption(page, "Showing 0–0 of 0")
        # The retry gives the worker work, so Operations re-reads every 10 s (app.ts opsBusy) and a redraw can move the
        # Filter popover under the click. A hidden tab skips only that periodic check; Clear all still reads the list.
        page.evaluate("() => Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => 'hidden'})")
        # The filter that emptied the list stays visible, so it can be cleared.
        page.get_by_role("button", name=re.compile("^Filter: failed")).click()  # active filters live in the Filter popover
        page.get_by_role("button", name="Clear all filters", exact=True).click()  # its rule is a builder row; Clear all drops it
        caption(page, "Showing 1–100 of 106")
        assert not errors
    finally:
        context.close()



def test_operations_follows_the_worker_only_while_it_has_work(browser, live_server, h):
    with transaction(h.app.state.engine, write=True) as db:
        waiting = outbox(db, h.seed["department_id"], "queued")
    context, page = sign_in(browser, live_server, "operator")
    reads = []
    page.on("requestfinished", lambda r: reads.append(r.url) if "/api/operations?" in r.url else None)
    try:
        # A controllable clock, installed before the app starts its 10-second check, instead of real waiting.
        page.clock.install()
        page.reload()
        navigate(page,"system/operations")
        ops = lambda r: "/api/operations?" in r.url
        # A notification is waiting to go out: the page follows it.
        with page.expect_request_finished(ops):
            page.clock.run_for(25_000)
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Outbox, waiting).state = "available_in_app"
        # The next read finds the worker idle; from then on the page waits for the pulse instead of re-reading.
        with page.expect_request_finished(ops):
            page.clock.run_for(25_000)
        expect(page.locator("#main")).to_have_attribute("data-loaded-view", "system")
        expect(page.locator("#main")).to_contain_text("Nothing waiting")
        idle = len(reads)
        page.clock.run_for(65_000)
        page.clock.run_for(500)
        assert len(reads) == idle
    finally:
        context.close()


def test_open_outbox_filter_keeps_clear_button_during_worker_poll(browser, live_server, h):
    with transaction(h.app.state.engine, write=True) as db:
        outbox(db, h.seed["department_id"], "queued")
        outbox(db, h.seed["department_id"], "failed")
    context, page = sign_in(browser, live_server, "operator")
    try:
        page.clock.install()
        page.reload()
        navigate(page, "system/operations")
        caption(page, "Showing 1–2 of 2")
        operations = "**/api/operations?*"
        clear = page.get_by_role("button", name="Clear all filters", exact=True)
        filtered = page.get_by_role("button", name=re.compile("^Filter: failed"))
        with holding(page) as held:
            held.hold(operations)
            page.get_by_role("button", name="Filter", exact=True).click()
            condition(page.locator(".dt-pop"), "State", ["failed"])
            wait_held(page, held[operations])
            before = clear.element_handle()
            held.release(operations)
            caption(page, "Showing 1–1 of 1")
            assert clear.evaluate("(node, before) => node === before && before.isConnected", before)

            held.hold(operations)
            page.keyboard.press("Escape")
            page.clock.fast_forward(10_001)
            wait_held(page, held[operations])
            # Open after the poll starts reading the page, so it has passed its first check for an open popover.
            filtered.click()
            anchor, before = filtered.element_handle(), clear.element_handle()
            poll_url = held[operations][0].request.url
            with page.expect_request_finished(lambda request: request.url == poll_url):
                held.release(operations)
            expect(page.locator("#main")).to_have_attribute("data-loaded-view", "system")
            page.clock.fast_forward(10_001)
            assert filtered.evaluate("(node, anchor) => node === anchor && anchor.isConnected", anchor)
            assert clear.evaluate("(node, before) => node === before && before.isConnected", before)
            before.click()
            caption(page, "Showing 1–2 of 2")
    finally:
        context.close()


@pytest.mark.parametrize('width,scheme', [(1440, 'light'), (390, 'dark')])
def test_operations_shows_only_what_is_queued_and_an_empty_outbox_plainly(browser, live_server, h, width, scheme):
    """F13 A-20/A-21/A-35: no rows of zero pills, no "Showing 0–0 of 0", a plain empty outbox. One card per part of the
    service, each fact said once; at 1440 they share one row."""
    context, page = sign_in(browser, live_server, 'operator', viewport={'width': width, 'height': 900}, color_scheme=scheme)
    try:
        navigate(page, 'system/operations')
        cards, main = page.locator('.ops-tile'), page.locator('#main')
        expect(cards.get_by_role('heading')).to_have_text(['Worker', 'Notifications', 'Scheduling jobs', 'Imports'])
        assert '0' not in cards.locator('.ops-state b').all_inner_texts()
        expect(part(page, 'Notifications')).to_contain_text('Nothing waiting')
        expect(part(page, 'Scheduling jobs')).to_contain_text('Nothing queued')
        expect(main).not_to_contain_text('matching events')
        expect(main.get_by_role('heading', name='No notifications waiting', exact=True)).to_be_visible()
        # No worker runs in this fixture: the verdict says so, and what waits because of it.
        expect(main.get_by_role('heading', name='1 thing needs attention', exact=True)).to_be_visible()
        expect(page.locator('.ops-wrong li')).to_have_text(['No worker has started: checks, auto-schedule and notifications wait'])
        if width == 1440:
            tops = cards.evaluate_all('ts => ts.map(t => Math.round(t.getBoundingClientRect().top))')
            assert len(tops) == 4 and len(set(tops)) == 1, tops
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    finally:
        context.close()


def test_operations_says_all_is_well_when_an_old_run_failed_and_nothing_waits(browser, live_server, h):
    """Finished jobs are counted for good: a run that failed long ago stays in its card, and is no fault of today."""
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.WorkerHeartbeat(worker_id='synthetic-worker', release='test', started_at=m.now(), last_seen_at=m.now()))
    context, page = sign_in(browser, live_server, 'operator')
    failed = {}

    def with_a_failed_run(route):
        body = route.fetch().json()
        body['metrics']['job_states']['failed'] = 1
        failed['seen'] = True
        route.fulfill(json=body)

    try:
        page.route('**/api/operations?*', with_a_failed_run)
        navigate(page, 'system/operations')
        expect(page.get_by_role('heading', name='Everything is running', exact=True)).to_be_visible()
        assert failed
        expect(part(page, 'Scheduling jobs')).to_contain_text('1failed')
        expect(page.locator('.ops-wrong')).to_have_count(0)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
