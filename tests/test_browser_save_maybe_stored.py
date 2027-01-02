"""A draft save that the server carried out although its answer never reached the page. Whatever the person does next in the
dialog, nothing is stored a second time without their knowing (real server, real browser)."""
import re
from contextlib import contextmanager, nullcontext

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in, navigate, planner_tool, route_fetch, wait_held, wait_until  # noqa: F401
from .test_browser_draft_check_press import pick
from .test_browser_schedule import at, show
from .test_browser_schedule_views import view
from .test_browser_session import end_sessions, identify_again
from .test_series_reconciliation import template

pytestmark = pytest.mark.browser


def quiet_draft(h, *people):
    """A draft without open places, so its check finds nothing: the case in which the retry would save by itself."""
    w = h.workspace('Quiet draft', '2026-10-14', '2026-10-21')
    for day, person in enumerate(people, 14):
        w = h.shift(w, *at(day), people=[person])['workspace']
    return w


def open_copy(page, h):
    w = quiet_draft(h, h.seed['people'][0])
    show(page, f"schedule/week/2026-10-14?edit={w['id']}")
    view(page).locator('.wk-check').first.click()
    expect(view(page).locator('.wk-check').first).to_be_checked()
    bar = page.locator('#selection-bar')
    expect(bar).to_contain_text('1')  # drawn after the tick
    copy = bar.get_by_role('button', name='Copy', exact=True)
    if copy.count():
        copy.click()
    else:
        bar.get_by_role('button', name=re.compile('More')).click()
        page.get_by_role('menuitem', name='Copy', exact=True).click()
    dialog = page.get_by_role('dialog', name=re.compile(r'^Copy 1 session to'))
    dialog.get_by_label('First day of the copies', exact=True).fill('2026-10-16')
    note = dialog.get_by_label('Change reason', exact=True)
    note.fill('First note')
    return w, dialog, dialog.get_by_role('button', name='Copy into draft', exact=True), 'shift.copy', lambda: note.fill('Second note')


def open_exchange(page, h):
    w = quiet_draft(h, *h.seed['people'][:2])
    show(page, f"schedule/week/2026-10-14?edit={w['id']}")
    planner_tool(page, 'Exchange two assignments')
    dialog = page.get_by_role('dialog', name='Exchange two assignments')
    for index, label in enumerate(('First assignment', 'Second assignment')):
        pick(dialog.get_by_label(label, exact=True), index)
    note = dialog.get_by_label('Change reason', exact=True)
    note.fill('First note')
    return w, dialog, dialog.get_by_role('button', name='Exchange', exact=True), 'draft.swap', lambda: note.fill('Second note')


def open_add_recurring(page, h):
    first, second = template(h, days=(4,)), template(h, days=(5,))
    w = quiet_draft(h, h.seed['people'][0])
    show(page, f"schedule/week/2026-10-14?edit={w['id']}")
    planner_tool(page, 'Add recurring sessions')
    dialog = page.get_by_role('dialog', name='Add recurring sessions', exact=True)

    def choose(series):
        dialog.get_by_role('button', name=re.compile('^Recurring sessions: ')).click()
        page.locator('.picker').get_by_role('option', name=re.compile(series['name'])).check()
        page.keyboard.press('Escape')
    choose(first)
    return w, dialog, dialog.get_by_role('button', name='Add sessions', exact=True), 'series.expand', lambda: choose(second)


def open_update_recurring(page, h):
    series = template(h, days=(4,))
    w = quiet_draft(h, h.seed['people'][0])
    w = h.command('coordinator', 'series.expand', {'workspace_id': w['id'], 'series_ids': [series['id']]},
                  revision=w['revision'])['workspace']
    show(page, f"schedule/week/2026-10-14?edit={w['id']}")
    planner_tool(page, 'Update recurring sessions')
    dialog = page.get_by_role('dialog', name='Update recurring sessions', exact=True)
    note = dialog.get_by_label('Change reason', exact=True)
    note.fill('First note')
    return w, dialog, dialog.get_by_role('button', name='Update sessions', exact=True), 'series.reconcile', lambda: note.fill('Second note')


DIALOGS = pytest.mark.parametrize('opened', [open_copy, open_exchange, open_add_recurring, open_update_recurring],
                                  ids=['copy', 'exchange', 'add-recurring', 'update-recurring'])


def stored(h, w):
    """Who works when: what a second save would change."""
    detail = h.detail(w)
    return detail['workspace']['revision'], sorted((s['start'], tuple(p['person_id'] for p in s['participants'])) for s in detail['shifts'])


def no_receipt_can_be_read(page):
    """The page asks for the receipt by itself once the server answers again, and that ends the doubt. Here it cannot."""
    page.route(re.compile(r'/api/commands/[0-9a-f-]{36}$'), lambda route: route.fulfill(
        status=503, json={'error': {'code': 'READ_UNAVAILABLE', 'message': 'Synthetic'}}))


def lose_closure(page, workspace):
    return page.evaluate("""([id, expected_revision]) => window.importBundle('api.js').then(m =>
        m.reconcileClosures(id, new URLSearchParams({expected_revision})).catch(e => e.code))""",
        [workspace['id'], workspace['revision']])


def closure_awaiting_check(page, workspace):
    """The reconnect probe sees no receipt at the same revision, too early to rule out a commit.
    A fresh check after the write deadline can settle it. Keep counting POSTs through that check."""
    keys = []

    def lose(route):
        keys.append(route.request.headers['idempotency-key'])
        route.abort('failed')

    page.clock.install()
    page.route('**/reconcile-closures?*', lose)
    with page.expect_response(lambda r: bool(keys) and r.url.endswith('/api/commands/' + keys[0])) as early:
        assert lose_closure(page, workspace) == 'SAVE_UNCONFIRMED'
    assert early.value.status == 404 and early.value.json()['error']['code'] == 'RECEIPT_NOT_FOUND'
    wait_until(page, lambda: page.evaluate("() => window.importBundle('api.js').then(m => !m.openSaveNow())"),
               'The first receipt check never ended')
    expect(page.locator('.planner-bar .check-rota-btn')).to_be_visible()
    page.clock.set_system_time(page.evaluate("""() => window.importBundle('api.js').then(m =>
        new Date(Date.now() + m.SAVE_TIMEOUT_MS).toISOString())"""))
    return keys


def save_without_an_answer(page, dialog, save, kind, stores=True):
    """The server saves, its answer is lost, and so is every repeat until the page gives up asking. `stores=False`: the
    save itself is still on its way. Returns what was sent."""
    held, over = [], []

    def hold(route):  # the route stays: taking it away could lose a request sent at that moment
        if route.request.post_data_json.get('kind') == kind and not over:
            held.append(route)
        else:
            route.continue_()
    page.route('**/api/commands', hold)
    began = page.evaluate('Date.now()')
    save.click()
    wait_held(page, held, count=1)
    if stores:
        answer = route_fetch(held[0])
        assert answer.ok, answer.text()
    sent = {'body': held[0].request.post_data, 'headers': held[0].request.all_headers()}
    key = sent['key'] = sent['headers']['idempotency-key']
    held[0].abort('failed')
    expect(page.locator('#save-state')).to_contain_text('Checking whether it saved', timeout=15000)
    page.clock.fast_forward(1500)
    wait_held(page, held, count=2)
    assert held[1].request.headers['idempotency-key'] == key
    page.clock.set_system_time(began + 181_000)
    held[1].abort('failed')
    expect(dialog).to_contain_text('Couldn’t confirm whether it saved.')
    over.append(True)
    page.clock.set_system_time(began + 5_000)
    return sent


@DIALOGS
@pytest.mark.parametrize('receipt', [True, False], ids=['receipt', 'no-receipt'])
def test_an_edit_after_a_save_without_an_answer_never_stores_it_twice(browser, live_server, h, opened, receipt):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        w, dialog, save, kind, edit = opened(page, h)
        before = stored(h, w)
        if not receipt:
            no_receipt_can_be_read(page)
        save_without_an_answer(page, dialog, save, kind)
        once = stored(h, w)
        assert once != before
        edit()
        sent = []
        page.on('request', lambda r: sent.append(r.post_data_json['expected_revision'])
                if r.url.endswith('/api/commands') and r.post_data_json['kind'] == kind else None)
        save.click()
        page.wait_for_function("""() => {const open = document.querySelector('dialog[open]');
            return !open || /could not be confirmed|went through after all/.test(open.textContent);}""")
        assert stored(h, w) == once
        expect(dialog).to_contain_text('Your earlier save went through after all' if receipt else 'it may be in the rota already')
        assert sent == ([] if receipt else [once[0] - 1])
    finally:
        context.close()


@DIALOGS
def test_the_same_values_again_after_a_save_without_an_answer_end_as_that_save(browser, live_server, h, opened):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        w, dialog, save, kind, _ = opened(page, h)
        key = save_without_an_answer(page, dialog, save, kind)['key']
        once = stored(h, w)
        with page.expect_request(lambda r: r.url.endswith('/api/commands') and r.post_data_json['kind'] == kind) as again:
            save.click()
        assert again.value.headers['idempotency-key'] == key
        expect(dialog).to_have_count(0)
        assert stored(h, w) == once
    finally:
        context.close()


@pytest.mark.parametrize('reopened', [False, True], ids=['same-dialog', 'opened-again'])
def test_an_exchange_answered_after_signing_in_again_is_not_swapped_back_by_an_edit(browser, live_server, h, reopened):
    """No outage: the session ends while the save is under way, the person signs in again, then the answer comes. It
    belongs to the session before, so the page discards it and does not know that the exchange was saved."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        w, dialog, save, kind, edit = open_exchange(page, h)
        before, held = chosen(dialog), []

        def hold(route):  # only this save, not the one after it
            if route.request.post_data_json.get('kind') == kind and not held:
                held.append(route)
            else:
                route.continue_()
        page.route('**/api/commands', hold)
        save.click()
        wait_held(page, held)
        answer = route_fetch(held[0])
        assert answer.ok, answer.text()
        once = stored(h, w)
        end_sessions(h, page)
        page.evaluate("window.dispatchEvent(new Event('online'))")  # the page reads its state again and finds the session ended
        shade = page.locator('dialog.login-resume')
        expect(shade.get_by_role('status')).to_be_visible()
        with rota_as_before(page, w):  # signed in again, the page reads the rota at once
            identify_again(shade, 'coordinator')[1].click()
            expect(shade).to_have_count(0)
            expect(dialog).to_be_visible()
            held[0].fulfill(response=answer)
            expect(dialog.get_by_role('alert')).to_have_text(re.compile('Couldn’t confirm whether it saved. Check the rota before trying again.'))
            expect(dialog).not_to_contain_text('discarded')
            expect(save).to_be_enabled()
            if reopened:
                close_exchange(page, dialog)
                fill_exchange(page, dialog)
            else:
                edit()
        assert chosen(dialog) == before
        press_and_nothing_more_is_stored(page, h, w, dialog, save, once)
        expect(dialog).not_to_contain_text('Nothing was saved')
    finally:
        context.close()


@pytest.mark.parametrize('order', ['first stored before the second arrives', 'first arrives after the second is stored'])
def test_a_first_save_still_running_when_its_receipt_is_asked_is_stored_only_once(browser, live_server, h, order):
    """The receipt says nothing yet, and the first save reaches the store later: just before the edited second one, or after
    it. Either way exactly one of the two is stored until the person presses again."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        w, dialog, save, kind, edit = open_exchange(page, h)
        before = stored(h, w)
        first = save_without_an_answer(page, dialog, save, kind, stores=False)
        assert stored(h, w) == before
        second = []

        def hold(route):  # only the second save, not what follows it
            if route.request.post_data_json.get('kind') == kind and not second:
                second.append(route)
            else:
                route.continue_()
        page.route('**/api/commands', hold)
        edit()
        with page.expect_response(lambda r: r.url.endswith('/api/commands/' + first['key'])) as receipt:
            save.click()
        assert receipt.value.status == 404
        wait_held(page, second)

        def arrive():
            return page.context.request.post(live_server + '/api/commands', data=first['body'], headers=first['headers'])
        if order.startswith('first stored'):
            assert arrive().status == 200
            once = stored(h, w)
            second[0].continue_()
            expect(dialog).to_contain_text('it may be in the rota already')
            assert stored(h, w) == once
        else:
            second[0].continue_()
            expect(dialog).to_have_count(0)
            once = stored(h, w)
            late = arrive()
            assert (late.status, late.json()['error']['code']) == (409, 'STALE_REVISION')
            assert stored(h, w) == once
        assert once[0] == before[0] + 1
    finally:
        context.close()


def close_exchange(page, dialog):
    dialog.get_by_role('button', name='Cancel', exact=True).click()
    discard = page.get_by_role('button', name=re.compile('^Discard'))
    page.wait_for_function("""() => !document.querySelector('dialog[open]')
        || [...document.querySelectorAll('dialog[open] button')].some(b => b.textContent.startsWith('Discard'))""")
    if discard.count():
        discard.click()
    expect(dialog).to_have_count(0)


def fill_exchange(page, dialog):
    planner_tool(page, 'Exchange two assignments')
    for index, label in enumerate(('First assignment', 'Second assignment')):
        pick(dialog.get_by_label(label, exact=True), index)
    dialog.get_by_label('Change reason', exact=True).fill('Second note')


def chosen(dialog):
    """Who is on the two chosen sessions, as the dialog shows it."""
    return [dialog.get_by_label(label, exact=True).evaluate('s => s.selectedOptions[0].textContent')
            for label in ('First assignment', 'Second assignment')]


@contextmanager
def rota_as_before(page, w):
    """Inside, the page cannot read this rota: neither by itself, told of the save by a live update, nor when asked to.
    Entered before the dialog is closed, or such a read lands first and the next dialog shows the exchange as made: one
    press there is the person's own decision to exchange the two back. What was asked for goes on at the end."""
    reads, over = [], []

    def hold(route):  # the route stays: taking it away could lose a request sent at that moment
        if over:
            route.continue_()
        else:
            reads.append(route)
    page.route(re.compile(r'/api/workspaces/' + w['id']), hold)
    yield reads
    over.append(True)
    for read in reads:
        read.continue_()


def press_and_nothing_more_is_stored(page, h, w, dialog, save, once):
    save.click()
    page.wait_for_function("""() => {const open = document.querySelector('dialog[open]');
        return !open || /may be in the rota already|try saving again/.test(open.textContent);}""")
    assert stored(h, w) == once
    expect(dialog).to_contain_text('an earlier save of yours could not be confirmed: it may be in the rota already')


@pytest.mark.parametrize('updates', [True, False], ids=['live-updates', 'no-live-updates'])
def test_a_dialog_opened_again_after_a_save_without_an_answer_stores_nothing_by_itself(browser, live_server, h, updates):
    # The browser's clock is moved to end the page's three minutes of asking; the session case below does without that.
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        w, dialog, save, kind, _ = open_exchange(page, h)
        before = chosen(dialog)
        no_receipt_can_be_read(page)
        lines = re.compile(r'/api/(events|pulse|workspaces/)')
        back, cut = [], []
        if not updates:
            page.route(lines, lambda route: route.continue_() if back else (cut.append(route), route.abort('failed')))
        save_without_an_answer(page, dialog, save, kind)
        once = stored(h, w)
        with rota_as_before(page, w) if updates else nullcontext():
            close_exchange(page, dialog)
            fill_exchange(page, dialog)
        if not updates:
            wait_held(page, cut)  # nothing new reached the page until here
        back.append(True)
        assert chosen(dialog) == before
        press_and_nothing_more_is_stored(page, h, w, dialog, save, once)
    finally:
        context.close()


def test_a_dialog_opened_while_the_rota_is_read_again_stores_nothing_by_itself(browser, live_server, h):
    """The page ends its hold when that read is done, but the dialog still shows the rota from before it."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        w, dialog, save, kind, _ = open_exchange(page, h)
        before = chosen(dialog)
        no_receipt_can_be_read(page)
        save_without_an_answer(page, dialog, save, kind)
        once = stored(h, w)
        with rota_as_before(page, w) as reads:
            close_exchange(page, dialog)
            page.get_by_role('button', name='Check the rota', exact=True).first.click()
            wait_held(page, reads)
            fill_exchange(page, dialog)
        expect(page.locator('#save-state')).not_to_contain_text('Couldn’t confirm')
        assert chosen(dialog) == before
        press_and_nothing_more_is_stored(page, h, w, dialog, save, once)
    finally:
        context.close()


@pytest.mark.parametrize('checked', [False, True], ids=['typed-and-pressed', 'check-on-screen'])
def test_the_same_exchange_open_in_a_second_tab_is_not_swapped_back(browser, live_server, h, checked):
    """The first tab exchanges the two. The second one still shows them as before, and one press there sends that exchange
    again: for the rota as it is now it would undo the first."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        w, dialog, save, kind, _ = open_exchange(page, h)
        other = context.new_page()
        other.goto(live_server)
        show(other, f"schedule/week/2026-10-14?edit={w['id']}")
        twin = other.get_by_role('dialog', name='Exchange two assignments')
        fill_exchange(other, twin)
        impact = twin.locator('.fx-changes')
        expect(impact).to_be_visible()  # its own check, made while both tabs show the same rota
        save.click()
        expect(dialog).to_have_count(0)
        once = stored(h, w)
        assert once[0] == w['revision'] + 1
        sent = []
        other.on('request', lambda r: sent.append(r.post_data_json['expected_revision'])
                 if r.url.endswith('/api/commands') and r.post_data_json['kind'] == kind else None)
        if not checked:  # typing takes that check off the screen, and the press comes before the next one
            twin.get_by_label('Change reason', exact=True).fill('Typed just now')
        twin.get_by_role('button', name='Exchange', exact=True).click()
        other.wait_for_function("""() => {const open = document.querySelector('dialog[open]');
            return !open || /The rota changed/.test(open.textContent);}""")
        assert stored(h, w) == once, 'swapped back without a second press'
        assert sent == [w['revision']]
        expect(twin).to_contain_text('Nothing was saved. Review the updated impact' if checked else
                                     'The rota changed before this exchange was checked, so nothing was saved. '
                                     'These two may have been exchanged already.')
        expect(impact).to_be_visible()  # what would change now
        twin.get_by_role('button', name='Exchange', exact=True).click()  # the person's own decision
        expect(twin).to_have_count(0)
        assert stored(h, w)[0] == once[0] + 1
    finally:
        context.close()
