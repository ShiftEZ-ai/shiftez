"""#4251 in Chromium, with held replies: a save of one's own is never lost to a reload of the page, and closing or leaving
the tab asks only while there is one."""
import json
import re

import pytest
from playwright.sync_api import expect

from .rules_support import rule_action, rule_row
from .test_browser import browser, live_server, route_fetch, sign_in, wait_held, wait_until  # noqa: F401
from .test_browser_about import open_about
from .test_browser_access_beside_updates import draft, own_leave, without
from .test_browser_access_pages import Reader, keep_messages
from .test_browser_audit_schedule_resize import DESKTOP, _rules_rota, _wait_planner_ready
from .test_browser_planner import _two_strengths_rota
from .test_browser_render_serial_pages import CATALOGUES
from .test_browser_save_maybe_stored import closure_awaiting_check, no_receipt_can_be_read

pytestmark = pytest.mark.browser

# One import for all: two first imports of one module file may answer in either order, and the saves would change places.
LOCK = """([rota, shifts, revision]) => {window.importBundle('api.js').then(m => {for (const id of shifts)
  m.command('shift.action', {workspace_id: rota, shift_ids: [id], action: 'lock', reason: 'Synthetic lock'}, undefined, revision).catch(() => 0);});}"""
SAVE = """() => {window.importBundle('api.js').then(m =>
  m.command('table_view.create', {table_key: 'people', name: 'Synthetic view', definition: {}})).catch(() => 0);}"""
SAID_LOCK = LOCK.replace('.catch(() => 0)', ".catch(e => window.importBundle('dom.js').then(d => d.reportError(e)))")  # as the page's own buttons
IDLE = "() => window.importBundle('api.js').then(m => !m.openSaveNow())"  # a promise: evaluated, never a page predicate
WAITS = 'The page reloads once your last change is saved.'
# Every listener that can ask on leaving, as the page has them now.
GUARDS = """(() => {const add = window.addEventListener, drop = window.removeEventListener, on = window.leaveGuards = new Set();
  window.addEventListener = function (type, run, ...rest) {if (type === 'beforeunload') on.add(run); return add.call(this, type, run, ...rest);};
  window.removeEventListener = function (type, run, ...rest) {if (type === 'beforeunload') on.delete(run); return drop.call(this, type, run, ...rest);};})()"""


@pytest.fixture
def rota(h):
    w = h.workspace('Synthetic rota')
    for day in ('2026-10-05', '2026-10-06'):
        w = h.shift(w, f'{day}T08:00:00+02:00', f'{day}T12:00:00+02:00')['workspace']
    return w


def open_page(browser, live_server, role, route):
    context, page = sign_in(browser, live_server, role, viewport=DESKTOP, route='home')
    updatable(page)
    page.goto(f'{live_server}/#{route}')
    page.reload()
    return context, page


def updatable(page):
    """The server can be updated under this page (`deploy`): pulses only from /api/pulse, which says the build."""
    page.newer, page.changed, page.moved = [], [], []

    def pulse(route):
        reply = route_fetch(route)
        body = reply.json()
        if page.changed:
            page.moved.append(page.changed.pop(0))
            body['changes'] = [{'scope': page.moved[-1], 'id': None}]
        page.told = {**body, 'activity': body['activity'] + len(page.moved), 'build': body['build'] + ''.join(page.newer)}
        route.fulfill(response=reply, json=page.told)
    page.route('**/api/events*', lambda route: route.abort())
    page.route('**/api/pulse', pulse)


def open_rota(browser, live_server, w, route=None):
    context, page = open_page(browser, live_server, 'coordinator', route or f"schedule/week/2026-10-04?edit={w['id']}")
    page.locator('.planner-main .wk').wait_for()
    _wait_planner_ready(page)
    page.evaluate('() => {window.sameDocument = true;}')
    return context, page


def deploy(page):
    page.newer.append('-next')
    page.evaluate("() => {dispatchEvent(new Event('online'));}")
    expect(page.locator('.update-bar')).to_be_visible(timeout=15000)


def someone_changes(page, scope):
    page.changed.append(scope)
    page.evaluate("() => {dispatchEvent(new Event('online'));}")
    wait_until(page, lambda: not page.changed, f'the {scope} pulse was never read')


def streamed_change(page, stream):
    """The same over the live stream, which marks the lists as changed at once, whatever the page is reading."""
    page.moved.append('catalogue')
    page.evaluate("() => {window.addEventListener('catalogue-changed', () => {window.listsChanged = true;});}")
    told = {**page.told, 'activity': page.told['activity'] + 1, 'changes': [{'scope': 'catalogue', 'id': None}]}
    stream.fulfill(content_type='text/event-stream', body=f'event: pulse\ndata: {json.dumps(told)}\n\n')
    page.wait_for_function('() => window.listsChanged')


def own_reload(page):
    """An old click handler fails in a tab older than its server: it reloads itself."""
    page.evaluate("() => document.body.addEventListener('click', () => {throw new TypeError('Synthetic old-bundle bug');}, {once: true})")
    page.evaluate("() => document.body.dispatchEvent(new MouseEvent('click'))")


def press_reload(page):
    page.locator('.update-bar').get_by_role('button', name='Reload', exact=True).click()


@pytest.mark.parametrize('leave', [own_reload, press_reload])
@pytest.mark.parametrize('state', ['queued', 'retried', 'checked'])
def test_a_reload_waits_until_every_save_is_on_the_server(browser, live_server, h, rota, state, leave):
    context, page = open_rota(browser, live_server, rota)
    shifts, held, passing = [s['id'] for s in h.detail(rota)['shifts']], [], []

    def hold(route):
        if passing or route.request.post_data_json.get('kind') != 'shift.action':
            return route.continue_()
        held.append(route)
        if state == 'retried':
            route.abort('failed')

    try:
        page.route('**/api/commands', hold)
        if state == 'checked':  # the check before an edit is slow
            page.evaluate("() => window.importBundle('api.js').then(m => m.guardDraftEdits(() => new Promise(r => {(window.allow ||= []).push(r);})))")
        page.evaluate(LOCK, [rota['id'], shifts, h.detail(rota)['workspace']['revision']])
        if state == 'checked':
            page.wait_for_function('() => window.allow?.length')
        else:
            wait_held(page, held)
        deploy(page)
        leave(page)
        expect(page.locator('#toast-tray')).to_contain_text(WAITS, timeout=15000)
        assert page.evaluate('() => window.sameDocument') is True
        passing.append(True)
        if state == 'checked':
            page.evaluate("() => window.importBundle('api.js').then(m => {m.guardDraftEdits(null); window.allow.forEach(r => r(true));})")
        elif state == 'queued':
            held.pop().continue_()
        page.wait_for_function('() => !window.sameDocument', timeout=30000)
        page.locator('.planner-main .wk').wait_for()
        assert [s['locked'] for s in h.detail(rota)['shifts']] == [True, True]
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.parametrize('leave,end', [(press_reload, 'refused'), (press_reload, 'unknown'), (own_reload, 'refused'), (own_reload, 'fault')])
def test_a_reload_gives_way_to_a_save_that_was_not_saved(browser, live_server, h, rota, leave, end):
    """Two saves, nothing typed: the first is refused, fails on the server or stays unknown, the second is saved. The page
    stays with the reason, and the next press reloads."""
    context, page = open_rota(browser, live_server, rota)
    first, second = [s['id'] for s in h.detail(rota)['shifts']]
    asked, held, closures = [], [], []
    page.on('dialog', lambda dialog: (asked.append(dialog.type), dialog.accept()))
    try:
        page.route('**/api/commands', lambda route: held.append(route) if route.request.post_data_json['kind'] == 'shift.action' else route.continue_())
        page.route('**/reconcile-closures?*', lambda route: closures.append(route))
        revision = h.detail(rota)['workspace']['revision']
        if end == 'unknown':
            # The lock advances the draft. A readable missing receipt would now prove the closure was not saved.
            no_receipt_can_be_read(page)
            page.evaluate("""([id, expected_revision]) => {window.importBundle('api.js').then(m =>
                m.reconcileClosures(id, new URLSearchParams({expected_revision}))).catch(() => 0);}""", [rota['id'], revision])
            wait_held(page, closures)
        page.evaluate(SAID_LOCK, [rota['id'], [second] if end == 'unknown' else [first, second], revision])
        wait_held(page, held)
        deploy(page)
        leave(page)
        expect(page.locator('#toast-tray')).to_contain_text(WAITS, timeout=15000)
        if end == 'unknown':
            closure = closures.pop()
            key = closure.request.headers['idempotency-key']
            with page.expect_response(lambda r: r.url.endswith('/api/commands/' + key)) as receipt:
                closure.abort('failed')
            assert receipt.value.status == 503
            reason = page.locator('.planner-bar .check-rota-btn')
        else:
            held.pop().fulfill(status=500 if end == 'fault' else 422, json={'error': {'code': 'SYNTHETIC', 'message': 'Synthetic refusal.'}})
            wait_held(page, held)
            reason = page.locator('#toast-tray').get_by_role('alert').filter(has_text='Synthetic refusal.')
        held.pop().continue_()
        expect(page.locator('#toast-tray')).not_to_contain_text(WAITS, timeout=15000)
        wait_until(page, lambda: page.evaluate(IDLE), 'the saves never ended')
        expect(reason).to_be_visible()
        again = page.locator('.update-bar').get_by_role('button', name='Reload', exact=True)
        expect(again).to_be_enabled()
        assert page.evaluate('() => window.sameDocument') is True and asked == []
        assert {s['id']: s['locked'] for s in h.detail(rota)['shifts']} == {first: False, second: True}
        assert not closures
        again.click()
        page.wait_for_function('() => !window.sameDocument')
        assert asked == (['beforeunload'] if end == 'unknown' else [])  # as on main: the browser's question
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.parametrize('asked', ['before', 'after'])
@pytest.mark.parametrize('leave,ends', [(press_reload, 'refused'), (own_reload, 'saved')])
def test_a_reload_waits_for_a_save_that_outlives_its_session(browser, live_server, h, leave, ends, asked):
    """A role is lost while a save is on its way: the app starts again without a reload. A Reload asked for `before` or
    `after` that waits for the save; how it ended is said once, and the page stays with it until the next press."""
    reader = Reader(browser, live_server, h, 'staff', 'coordinator')
    page = reader.page
    try:
        updatable(page)
        page.reload()  # ends the live stream of the version before
        draft(h, page)
        page.evaluate('() => {window.sameDocument = true;}')
        keep_messages(page)
        save = own_leave(page, h)
        reply = route_fetch(save) if ends == 'saved' else None
        deploy(page)
        if asked == 'before':
            leave(page)
            expect(page.locator('#toast-tray')).to_contain_text(WAITS, timeout=15000)
        reader.lose('coordinator')
        page.evaluate("() => {dispatchEvent(new Event('online'));}")
        without(page, 'Coordinator')
        if asked == 'after':
            leave(page)
            expect(page.locator('#toast-tray')).to_contain_text(WAITS, timeout=15000)
        said = page.locator('.toast').filter(has_text='The change you were saving')
        expect(said).to_have_count(0)
        assert page.evaluate('() => window.sameDocument') is True
        assert page.evaluate(IDLE) is False
        save.fulfill(response=reply) if reply else save.continue_()
        expect(said).to_have_text(re.compile(f"The change you were saving was {'' if reply else 'not '}saved\\."), timeout=15000)
        wait_until(page, lambda: page.evaluate(IDLE), 'the save never ended')
        expect(page.locator('#toast-tray')).not_to_contain_text(WAITS)
        again = page.locator('.update-bar').get_by_role('button', name='Reload', exact=True)
        expect(again).to_be_enabled()
        page.evaluate('() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))')
        expect(said).to_have_count(1)
        assert page.evaluate('() => window.sameDocument') is True
        again.click()
        page.wait_for_function('() => !window.sameDocument')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        reader.context.close()


def test_leaving_the_tab_asks_only_while_a_save_is_open_or_unconfirmed(browser, live_server, h, rota):
    context, page = open_rota(browser, live_server, rota)
    asked, held = [], []

    def stay(dialog):
        asked.append(dialog.type)
        dialog.dismiss()

    def reload(event):
        page.locator('.planner-bar').click(position={'x': 2, 'y': 2})  # the browser asks only on a page somebody used
        with page.expect_event(event, timeout=15000):
            page.evaluate('() => {setTimeout(() => location.reload());}')

    def stays():
        page.evaluate('() => {window.sameDocument = true;}')
        reload('dialog')
        assert asked.pop() == 'beforeunload' and page.evaluate('() => window.sameDocument') is True

    def leaves():
        reload('load')
        assert not asked
        page.locator('.planner-main .wk').wait_for()
        _wait_planner_ready(page)

    try:
        context.add_init_script(GUARDS)
        page.on('dialog', stay)
        leaves()
        guards = page.evaluate('() => window.leaveGuards.size')
        shift = h.detail(rota)['shifts'][0]['id']
        page.route('**/api/commands', lambda route: held.append(route) if route.request.post_data_json['kind'] == 'shift.action' else route.continue_())
        page.evaluate(LOCK, [rota['id'], [shift], h.detail(rota)['workspace']['revision']])
        wait_held(page, held)
        assert page.evaluate('() => window.leaveGuards.size') == guards + 1
        stays()
        held.pop().continue_()
        wait_until(page, lambda: page.evaluate(IDLE), 'the save never ended')
        assert page.evaluate('() => window.leaveGuards.size') == guards  # nothing keeps the page out of the back/forward cache
        leaves()

        keys = closure_awaiting_check(page, h.detail(rota)['workspace'])
        check = page.locator('.planner-bar .check-rota-btn')
        expect(check).to_be_visible()
        stays()
        with page.expect_response(lambda r: r.url.endswith('/api/commands/' + keys[0])) as late:
            check.click()
        assert late.value.status == 404 and late.value.json()['error']['code'] == 'RECEIPT_NOT_FOUND'
        expect(check).to_have_count(0, timeout=15000)
        assert len(keys) == 1
        assert page.evaluate('() => window.leaveGuards.size') == guards
        leaves()
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.parametrize('form', ['reason', 'adjustment'])
def test_the_own_reload_keeps_a_typed_form(browser, live_server, h, form):
    """The fill panel's reason to break a rule, and a rule's adjustment in the rules panel: the update is offered instead."""
    if form == 'reason':
        context, page = open_rota(browser, live_server, _two_strengths_rota(h))
        page.locator('button.pchip.empty, button.pchip.gap').first.click()
        page.locator('.wk-panel').get_by_role('button', name=re.compile(r'^Break rule and assign ')).first.click()
        box, typed = page.locator('form.wk-override').get_by_role('textbox').first, 'Only cover available this morning'
    else:
        w, _ = _rules_rota(h)
        context, page = open_rota(browser, live_server, w, f"schedule/week/{w['starts_on']}?edit={w['id']}")
        page.get_by_role('button', name='Rules for Continuity clinic', exact=True).click()
        panel = page.get_by_role('dialog', name='Continuity clinic', exact=True)
        rule_action(rule_row(panel, 'Weekly duty limit'), 'Adjust for this rota')
        box, typed = panel.get_by_role('form', name='Adjust for this rota', exact=True).get_by_role('spinbutton'), '6'
    try:
        box.fill(typed)
        deploy(page)
        own_reload(page)
        expect(page.locator('.update-bar')).to_contain_text('Reloading loses the entries not yet saved.')
        page.evaluate('() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))')
        assert page.evaluate('() => window.sameDocument') is True
        expect(box).to_have_value(typed)
    finally:
        context.close()


@pytest.mark.parametrize('button', ['bar', 'about', 'failed'])
def test_a_pressed_reload_asks_first_when_something_is_typed(browser, live_server, h, button):
    """Typed after the update was offered: the update bar's Reload, and Reload to update in About and on a page that failed,
    ask with the page's own question. Keep editing keeps the text, Discard changes reloads (the browser does not ask
    again), and with nothing typed the press reloads at once."""
    context, page = open_page(browser, live_server, 'admin', 'configuration/department')
    asked, held, streams = [], [], []
    page.route('**/api/events*', lambda route: streams.append(route))
    page.on('dialog', lambda dialog: (asked.append(dialog.type), dialog.accept()))
    page.route('**/api/about', h.route_json('admin', '/api/about', lambda body: {**body, 'release': '9.9.9+synthetic'}))
    typed, field = 'Fictional unsaved department', page.get_by_label('Department name', exact=True)
    question = page.get_by_role('dialog', name='Leave this page?', exact=True)

    def offered(typing):
        """The button, on a page drawn anew. A page that failed has it only with something unsaved, or a window open."""
        page.unroute(CATALOGUES)
        held.clear()
        streams.clear()
        page.reload()
        expect(field).to_be_visible(timeout=20000)
        wait_held(page, streams)
        page.evaluate('() => {window.sameDocument = true;}')
        deploy(page)
        if button == 'bar':
            return page.locator('.update-bar').get_by_role('button', name='Reload', exact=True)
        if button == 'failed':
            # The lists change again while a refresh reads them, so its draw has to read them itself, and that is refused.
            # They stay held until the next reload: no newer draw takes the notice away before the press.
            page.route(CATALOGUES, lambda route: held.append(route))
            someone_changes(page, 'people')
            wait_held(page, held)
            streamed_change(page, streams.pop())
            held.pop().continue_()
            expect(page.locator('#main:not([data-loaded-view])')).to_have_count(1, timeout=15000)  # the draw has begun
            wait_held(page, held)
            if typing:
                field.fill(typed)
            else:
                about = open_about(page)
            held.pop().fulfill(status=422, json={'error': {'code': 'SCHEMA_INVALID', 'message': 'Synthetic refusal'}})
            again = page.locator('#main > .redraw-failed').get_by_role('button', name='Reload to update', exact=True)
            expect(again).to_be_visible(timeout=15000)
            if not typing:
                page.keyboard.press('Escape')
                expect(about).to_have_count(0)
            return again
        return page.get_by_role('button', name='Reload to update', exact=True)

    def press(again):
        if button == 'about' and not again.count():
            open_about(page)
        again.click()

    try:
        press(offered(typing=False))
        page.wait_for_function('() => !window.sameDocument')
        again = offered(typing=True)
        field.fill(typed)
        press(again)
        expect(question).to_contain_text('Your changes on this page are lost if you reload it.')
        question.get_by_role('button', name='Keep editing', exact=True).click()
        expect(question).to_have_count(0)
        expect(field).to_have_value(typed)
        press(again)
        question.get_by_role('button', name='Discard changes', exact=True).click()
        page.wait_for_function('() => !window.sameDocument')
        assert asked == []
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.parametrize('before', ['', 'First text'])
def test_text_typed_while_a_pressed_reload_waits_for_a_save_is_asked_about(browser, live_server, h, before):
    """Reload waits for a save first and asks afterwards, once, so the answer covers everything typed until then, whether
    or not something was typed at the press. A save begun over the question is waited for too, and then it asks again."""
    context, page = open_page(browser, live_server, 'admin', 'configuration/department')
    held, field = [], page.get_by_label('Department name', exact=True)
    try:
        expect(field).to_be_visible(timeout=20000)
        page.evaluate('() => {window.sameDocument = true;}')
        page.route('**/api/commands', lambda route: held.append(route))
        page.evaluate(SAVE)
        wait_held(page, held)
        deploy(page)
        if before:
            field.fill(before)
        press_reload(page)
        expect(page.locator('#toast-tray')).to_contain_text(WAITS, timeout=15000)
        question = page.get_by_role('dialog', name='Leave this page?', exact=True)
        expect(question).to_have_count(0)
        field.fill('Fictional unsaved department')
        held.pop().fulfill(json={})
        expect(question).to_contain_text('Your changes on this page are lost if you reload it.')
        question.get_by_role('button', name='Keep editing', exact=True).click()
        expect(field).to_have_value('Fictional unsaved department')
        press_reload(page)
        expect(question).to_be_visible()
        page.evaluate(SAVE)
        wait_held(page, held)
        question.get_by_role('button', name='Discard changes', exact=True).click()
        expect(question).to_have_count(0)
        expect(page.locator('#toast-tray')).to_contain_text(WAITS, timeout=15000)
        assert page.evaluate('() => window.sameDocument') is True
        held.pop().fulfill(json={})
        question.get_by_role('button', name='Discard changes', exact=True).click()
        page.wait_for_function('() => !window.sameDocument')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
