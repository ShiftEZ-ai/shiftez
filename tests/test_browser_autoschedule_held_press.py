"""The Auto-schedule panel draws itself again on every progress update. A control held down keeps its press: the redraw
waits for the release, then the newest state is drawn (dom.ts pressEnds). The hold ends whatever happens to the release.
(The other parts of the page: test_browser_held_press.py.)"""
import re
from contextlib import contextmanager

import pytest
from playwright.sync_api import expect

from apps.worker.main import process_one
from .test_browser import browser, holding, live_server, navigate, open_rota, open_scheduling, pause_clock, reads_settled, reads_settled_in_press, reconnect, sign_in, step_clock, wait_held, wait_until  # noqa: F401
from .test_browser_autoschedule_budget import needs_more_time_run
from .test_browser_autoschedule_live import rota, start_run
from .test_browser_autoschedule_liveness import Worker
from .test_browser_autoschedule_review import _run, _seed_sunday_and_monday, _undo
from .test_browser_cp_sat import _apply, _finish, cp_server  # noqa: F401

pytestmark = pytest.mark.browser
FRAMES = '() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))'
KEYS = {'keyboard': 'Space', 'enter': 'Enter'}
INPUTS = ['mouse', 'touch', 'keyboard']
HELD = '#auto-panel [data-test-held]'
DESK = {'width': 1440, 'height': 1000}


class Press:
    """One press held down on `button` until `release`."""
    def __init__(self, page, pointer, button):
        self.page, self.pointer = page, pointer
        button.evaluate("n => Promise.all((n.closest('.auto-panel') || n).getAnimations({subtree: true}).filter(a => a.effect.getTiming().iterations !== Infinity).map(a => a.finished.catch(() => {})))")
        self.x, self.y = button.evaluate("""n => {n.scrollIntoView({block: 'nearest', behavior: 'instant'}); const r = n.getBoundingClientRect();
            return [r.left + r.width / 2, r.top + r.height / 2];}""")
        # What is under the press when it begins is the button itself: nothing below can pass by pressing something else.
        assert button.evaluate("(n, [x, y]) => n.contains(document.elementFromPoint(x, y))", [self.x, self.y])
        # Marked, so a test sees whether the panel still shows this very button.
        button.evaluate("""n => {n.dataset.testHeld = ''; window.pressedOn = false;
            for (const t of ['pointerdown', 'keydown']) addEventListener(t, e => {window.pressedOn = n.contains(e.target);}, {capture: true, once: true});}""")
        if pointer in KEYS:
            button.focus()
            page.keyboard.down(KEYS[pointer])
            assert page.evaluate("window.pressedOn"), 'the press did not land on the button'
            return
        self.cdp = page.context.new_cdp_session(page)
        if pointer == 'mouse':
            page.mouse.move(self.x, self.y)
            page.mouse.down()
        elif pointer == 'pen':
            self.pen('mouseMoved', 0)
            self.pen('mousePressed', 1)
        else:
            self.touch('touchStart', [{'x': self.x, 'y': self.y}])
        assert page.evaluate("window.pressedOn"), 'the press did not land on the button'

    def pen(self, kind, buttons):
        self.cdp.send('Input.dispatchMouseEvent', {'type': kind, 'x': self.x, 'y': self.y, 'pointerType': 'pen', 'buttons': buttons,
                                                   **({} if kind == 'mouseMoved' else {'button': 'left', 'clickCount': 1})})

    def touch(self, kind, points):
        self.cdp.send('Input.dispatchTouchEvent', {'type': kind, 'touchPoints': points})

    def release(self):
        if self.pointer in KEYS:
            self.page.keyboard.up(KEYS[self.pointer])
        elif self.pointer == 'mouse':
            self.page.mouse.up()
        elif self.pointer == 'pen':
            self.pen('mouseReleased', 0)
        else:
            self.touch('touchEnd', [])


class Reads:
    """The page's reads of the jobs, held back on demand: one redraw of the panel comes exactly when the test says so."""
    def __init__(self, page):
        self.page, self.holds, self.held = page, False, []
        page.route(re.compile(r'/api/jobs(\?|/[^/?]+(/status)?(\?|$))'), lambda route: self.held.append(route) if self.holds else route.fallback())

    def hold(self):
        """The next read is on its way: until `deliver` nothing draws the panel again."""
        self.holds = True
        wait_until(self.page, lambda: self.held, 'the panel read no jobs')

    def deliver(self, again=False):
        """The read's answer arrives, and what it draws is drawn. `again`: the read after it is held once more."""
        self.holds, waiting = again, self.held[:]
        self.held.clear()
        for route in waiting:
            with self.page.expect_event('requestfinished', lambda r, sent=route.request: r == sent):
                route.fallback()
        self.page.evaluate(FRAMES)

    def deliver_in_press(self):
        """The answer arrives while a button is held down, with every read it leads to. The page's clock stands still
        meanwhile, so the press never lasts as long as its limit, however slow the server is; `let_go` starts it again."""
        pause_clock(self.page)
        self.holds, waiting = False, self.held[:]
        self.held.clear()
        for route in waiting:
            route.fallback()
        reads_settled_in_press(self.page)

    def let_go(self, press):
        press.release()
        self.page.clock.resume()


@contextmanager
def searching(browser, cp_server, h, pointer='mouse'):
    """A search going on with its panel open; the panel draws itself again on every read of the run."""
    context, page, stream, w, _ = start_run(browser, cp_server, h, [(4, 8, [])], has_touch=pointer == 'touch')
    try:
        stream.progress = {'stage': 'improving', 'elapsed_seconds': 8, 'search_started_seconds': 4}
        reads = Reads(page)
        open_scheduling(page)
        expect(page.locator('#auto-panel').get_by_role('button', name='Stop and keep best', exact=True)).to_be_enabled()
        reads.hold()
        yield page, stream, w, reads
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
        for job in h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs']:
            if job['status'] in ('queued', 'running'):
                h.command('coordinator', 'job.cancel', {'reason': 'Browser test clean-up'}, job['id'], job['revision'])


def commands(page):
    """The commands the page sends from now on: (kind, the kind of run or check it starts, the target; for Apply the run)."""
    sent = []
    page.on('request', lambda r: r.method == 'POST' and r.url.endswith('/api/commands') and sent.append(
        (r.post_data_json['kind'], (r.post_data_json.get('payload') or {}).get('kind'), r.post_data_json.get('target_id') or (r.post_data_json.get('payload') or {}).get('job_id'))))
    return sent


def own(sent):
    """What the person's presses sent: the page also starts rota checks of its own."""
    return [(kind, target) for kind, started, target in sent if started != 'validation']


# The button, its dialog, the dialog's own button and the command it sends.
STOP = ('Stop and keep best', 'Stop and keep best', 'Stop and keep best', 'job.stop_keep_best')
ADD = ('Add 5 min', 'Add search time', 'Add time', 'job.add_time')


def confirm(page, title, button):
    dialog = page.get_by_role('dialog', name=title, exact=True)
    expect(page.locator('dialog[open]')).to_have_count(1)  # its own dialog and no other
    dialog.get_by_label('Reason', exact=True).fill('Good enough')
    dialog.get_by_role('button', name=button, exact=True).click()


@pytest.mark.parametrize('button,pointer', [(b, p) for b in (STOP, ADD) for p in [*INPUTS, 'enter', 'pen']], ids=lambda x: x if isinstance(x, str) else x[0])
def test_stop_and_add_time_do_their_own_action_once_when_progress_arrives_during_the_press(browser, cp_server, h, button, pointer):
    name, title, yes, kind = button
    with searching(browser, cp_server, h, pointer) as (page, stream, w, reads):
        run = h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'][0]['id']
        sent = commands(page)
        press = Press(page, pointer, page.locator('#auto-panel').get_by_role('button', name=name, exact=True))
        reads.deliver()
        press.release()
        expect(page.get_by_role('dialog', name=title, exact=True)).to_have_count(1)
        expect(page.locator(HELD)).to_have_count(0)  # and the panel goes on: what waited is drawn
        confirm(page, title, yes)
        wait_until(page, lambda: own(sent), 'nothing was sent')
        reads_settled(page)
        assert own(sent) == [(kind, run)], sent


@pytest.mark.parametrize('appears', [True, False], ids=['one appears', 'still none'])
@pytest.mark.parametrize('pointer', INPUTS)
def test_cancel_acts_once_while_the_panel_says_no_worker_is_running(browser, cp_server, h, pointer, appears):
    """No scheduling worker: Cancel is the run's one button, under a warning, and the panel asks for the worker again during
    the press. One has checked in: the warning goes and everything below it moves up. Still none: the warning stays."""
    w, _ = rota(h, [(4, 8, [])])
    h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'}, revision=w['revision'])  # queued
    context, page = sign_in(browser, cp_server, 'coordinator', viewport=DESK, has_touch=pointer == 'touch')
    try:
        worker = Worker(page, cp_server, w['id'])
        worker.liveness = {'worker_liveness': 'never_seen', 'worker_heartbeat_max_age_seconds': 3600}
        reads = Reads(page)
        open_rota(page, w['id'])
        reads_settled(page)
        open_scheduling(page)
        panel = page.locator('#auto-panel')
        page.clock.fast_forward(30_500)
        expect(panel).to_contain_text('No scheduling worker is running yet.')
        reads_settled(page)
        run = h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'][0]['id']
        sent = commands(page)
        reads.holds = True
        page.clock.fast_forward(30_500)
        reads.hold()
        if appears:
            worker.liveness = {'worker_liveness': 'running', 'worker_heartbeat_max_age_seconds': 3600}
        cancel = panel.locator('.run-cancel')
        press = Press(page, pointer, cancel)
        reads.deliver_in_press()
        reads.let_go(press)
        expect(cancel).to_contain_text('Discard this run?')
        assert own(sent) == [] and page.locator('dialog[open]').count() == 0
        reads_settled(page)  # what waited is drawn, and Cancel still asks
        expect(panel).to_contain_text('Queued.' if appears else 'No scheduling worker is running yet.')
        expect(panel.locator('.auto-liveness-note')).to_have_count(0 if appears else 1)
        expect(cancel).to_contain_text('Discard this run?')
        cancel.click()
        wait_until(page, lambda: own(sent), 'nothing was sent')
        reads_settled(page)
        assert own(sent) == [('job.cancel', run)], sent
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.parametrize('pointer', INPUTS)
def test_cancel_asks_first_when_progress_arrives_during_the_press(browser, cp_server, h, pointer):
    """Cancel stays mounted during a run, so its press counted before as well."""
    with searching(browser, cp_server, h, pointer) as (page, stream, w, reads):
        cancel = page.locator('#auto-panel .run-cancel')
        press = Press(page, pointer, cancel)
        reads.deliver()
        press.release()
        expect(cancel).to_contain_text('Discard this run?')


@pytest.mark.parametrize('redraw', ['during the press', 'after the press'])
@pytest.mark.parametrize('pointer', INPUTS)
def test_cancel_goes_on_asking_when_the_page_is_drawn_again_and_never_acts_unasked(browser, cp_server, h, pointer, redraw):
    """A live update builds the page anew, with a new panel and a new Cancel, and swaps it in. One press only ever asks: the
    question stands on the new button too, for the same run, and only a second press cancels the run, once."""
    with searching(browser, cp_server, h, pointer) as (page, stream, w, reads):
        reads.deliver()
        reads_settled(page)
        run = h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'][0]['id']
        cancel = page.locator('#auto-panel .run-cancel')
        old, sent = cancel.element_handle(), commands(page)
        press = Press(page, pointer, cancel)
        if redraw == 'during the press':
            # The page's clock moves by 10 ms at a time: however slow the machine, the press never lasts as long as its limit.
            pause_clock(page)
            reconnect(page)
            wait_until(page, lambda: step_clock(page) or page.evaluate("async () => (await importBundle('dom.js')).behind.has(document.querySelector('#main'))"),
                       'the new page never waited for the press')
            assert old.evaluate('n => n.isConnected')
            press.release()
            expect(cancel).to_contain_text('Discard this run?')
            page.clock.resume()
        else:
            press.release()
            expect(cancel).to_contain_text('Discard this run?')
            reconnect(page)
        page.wait_for_function('n => !n.isConnected', arg=old)
        expect(cancel).to_contain_text('Discard this run?')
        assert own(sent) == []
        cancel.click()
        wait_until(page, lambda: own(sent), 'nothing was sent')
        reads_settled(page)
        assert own(sent) == [('job.cancel', run)], sent


def test_what_waited_for_the_release_is_drawn_once_in_its_newest_state(browser, cp_server, h):
    with searching(browser, cp_server, h) as (page, stream, w, reads):
        stage = page.locator('#auto-panel .auto-stage')
        before = stage.inner_text()
        press = Press(page, 'mouse', page.locator('#auto-panel').get_by_role('button', name='Stop and keep best', exact=True))
        page.evaluate("""() => {window.draws = 0; new MutationObserver(all => {for (const m of all) for (const n of m.addedNodes)
            if (n instanceof Element && n.matches('.auto-progress')) window.draws++;}).observe(document.querySelector('#auto-panel'), {childList: true, subtree: true});}""")
        stream.progress = {'stage': 'improving', 'elapsed_seconds': 24, 'search_started_seconds': 4}
        reads.deliver()
        assert stage.inner_text() == before and page.evaluate('window.draws') == 0  # stands still under the press
        stream.progress = {'stage': 'improving', 'elapsed_seconds': 44, 'search_started_seconds': 4}
        reads.holds = True
        press.release()
        wait_until(page, lambda: reads.held, 'the panel did not read again after the release')
        reads.deliver(again=True)
        expect(stage).to_contain_text('40 s used')
        assert page.evaluate('window.draws') == 1


def _outside(page, press):
    page.mouse.move(5, 5)
    page.mouse.up()


def _out_of_the_window(page, press):
    page.mouse.move(-40, -40)
    page.mouse.up()


def _tab_hidden(page, press):
    page.evaluate("""() => {Object.defineProperty(document, 'hidden', {configurable: true, get: () => true});
        document.dispatchEvent(new Event('visibilitychange')); delete document.hidden;}""")


ENDS = {
    'released outside the button': ('mouse', _outside),
    'released outside the window': ('mouse', _out_of_the_window),
    'the browser took the finger': ('touch', lambda page, press: press.touch('touchCancel', [])),
    'focus moved on': ('keyboard', lambda page, press: page.evaluate("document.activeElement.blur()")),
    'the key came up elsewhere': ('keyboard', lambda page, press: page.evaluate("document.body.dispatchEvent(new KeyboardEvent('keyup', {key: ' ', bubbles: true}))")),
    'the window was left': ('mouse', lambda page, press: page.evaluate("window.dispatchEvent(new Event('blur'))")),
    'the tab was hidden': ('mouse', _tab_hidden),
    'nothing came at all': ('mouse', lambda page, press: page.clock.run_for(5000)),
}


@pytest.mark.parametrize('end', ENDS)
def test_a_hold_always_ends_and_the_panel_goes_on(browser, cp_server, h, end):
    pointer, let_go = ENDS[end]
    with searching(browser, cp_server, h, pointer) as (page, stream, w, reads):
        press = Press(page, pointer, page.locator('#auto-panel').get_by_role('button', name='Stop and keep best', exact=True))
        reads.deliver()
        assert page.locator(HELD).count() == 1  # held: the panel waits
        let_go(page, press)
        expect(page.locator(HELD)).to_have_count(0)
        assert page.locator('dialog[open]').count() == 0  # nothing is pressed for the person


@pytest.mark.parametrize('status,code', [(403, 'FORBIDDEN'), (404, 'NOT_FOUND')])
@pytest.mark.parametrize('pointer', INPUTS)
def test_a_refused_panel_is_emptied_at_once_whatever_is_held_down(browser, cp_server, h, pointer, status, code):
    """The runs are no longer this person's to read: nothing of them stays, and no time passes on the page's clock."""
    with finished(browser, cp_server, h, pointer) as (page, panel, w):
        apply = panel.get_by_role('button', name='Apply 1 change', exact=True)
        expect(apply).to_be_enabled(timeout=15000)
        reads_settled(page)
        reads = news(page, h, w)
        press = Press(page, pointer, apply)
        pause_clock(page)
        reads.holds = False
        for route in reads.held:
            route.fulfill(status=status, json={'error': {'code': code, 'message': 'Synthetic failure.'}})
        reads.held.clear()
        wait_until(page, lambda: not apply.count(), 'the press keeps the refused run on screen')
        expect(panel.get_by_role('region', name='Review')).to_have_count(0)
        expect(panel).to_contain_text('Not available for your role.' if status == 403 else 'Couldn’t load auto-schedule')
        expect(panel).not_to_contain_text('Showing the last result')
        press.release()
        page.clock.resume()
        page.evaluate(FRAMES)
        assert page.locator('dialog[open]').count() == 0


@pytest.mark.parametrize('button', [STOP, ADD], ids=lambda b: b[0])
@pytest.mark.parametrize('pointer', ['mouse', 'touch'])
def test_stop_and_add_time_say_so_when_their_run_ended_during_the_press_and_leave_a_newer_run_alone(browser, cp_server, h, button, pointer):
    name, title, yes, kind = button
    with searching(browser, cp_server, h, pointer) as (page, stream, w, reads):
        first = h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'][0]['id']
        sent = commands(page)
        assert process_one(h.app.state.engine)  # the run ends, and someone starts another: the page has not read it yet
        h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'}, revision=h.detail(w)['workspace']['revision'])
        newer = h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'][0]
        assert newer['id'] != first
        stream.on = False
        press = Press(page, pointer, page.locator('#auto-panel').get_by_role('button', name=name, exact=True))
        reads.deliver_in_press()
        # Confirmed before the panel has read the newer run: the server refuses it. (Once the newer run is shown, the page
        # itself sends nothing: test_browser_autoschedule_press_run.py.)
        reads.holds = True
        reads.let_go(press)
        confirm(page, title, yes)
        expect(page.get_by_text('This run has already finished; review its result').first).to_be_visible()
        assert own(sent) == [(kind, first)], sent
        now = h.get('coordinator', '/api/jobs/' + newer['id'])['job']
        assert (now['status'], now['revision']) == (newer['status'], newer['revision'])


def news(page, h, w, kind='validation'):
    """A check (or another run) of the rota has finished elsewhere, and the open panel's read of it is on its way."""
    reads = Reads(page)
    reads.holds = True
    h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': kind}, revision=h.detail(w)['workspace']['revision'])
    assert process_one(h.app.state.engine)
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")  # back on the tab
    reads.hold()
    return reads


@contextmanager
def finished(browser, cp_server, h, pointer, applied=False):
    """A finished run with one change to apply (or `applied`), read and drawn."""
    w = _seed_sunday_and_monday(h, 'Held panel')
    context, page = sign_in(browser, cp_server, 'coordinator', viewport=DESK, has_touch=pointer == 'touch')
    try:
        open_rota(page, w['id'])
        open_scheduling(page)
        panel = page.locator('#auto-panel')
        _run(page, h, panel)
        _finish(page, h)
        reads_settled(page)  # the panel has read the result, however long the server needs for it
        if applied:
            _apply(page, h, panel, 'Apply 1 change')
        yield page, panel, w
    finally:
        context.close()


@pytest.mark.parametrize('pointer', INPUTS)
@pytest.mark.parametrize('name,kind', [('Apply 1 change', 'generation.apply'), ('Undo', 'workspace.undo')])
def test_apply_and_undo_act_once_when_a_finished_check_redraws_the_panel_during_the_press(browser, cp_server, h, name, kind, pointer):
    with finished(browser, cp_server, h, pointer, applied=name == 'Undo') as (page, panel, w):
        button = _undo(panel) if name == 'Undo' else panel.get_by_role('button', name=name, exact=True)
        expect(button).to_be_enabled(timeout=15000)
        reads_settled(page)
        sent = commands(page)
        reads = news(page, h, w)
        press = Press(page, pointer, button)
        reads.deliver_in_press()
        reads.let_go(press)
        wait_until(page, lambda: sent, 'the press was lost', 15)
        reads_settled(page)
        assert [k for k, _ in own(sent)] == [kind], sent  # its own action, once, and no other button's


@pytest.mark.parametrize('name,kind', [('Apply 1 change', 'generation.apply'), ('Undo', 'workspace.undo')])
def test_apply_and_undo_are_sent_once_though_the_page_was_left_before_the_answer(browser, cp_server, h, name, kind):
    """The request is on its way when the person goes to another page and comes back: the button is still busy with it, and
    a second press sends nothing, neither now nor once the answer is there."""
    with finished(browser, cp_server, h, 'mouse', applied=name == 'Undo') as (page, panel, w), holding(page) as held:
        button = _undo(panel) if name == 'Undo' else panel.get_by_role('button', name=name, exact=True)
        expect(button).to_be_enabled(timeout=15000)
        reads_settled(page)
        sent = commands(page)
        held.hold('**/api/commands')
        button.click()
        wait_held(page, held['**/api/commands'])
        on_its_way = [route.request for route in held['**/api/commands']]
        navigate(page, 'home')
        reads_settled(page, on_its_way)
        open_rota(page, w['id'])
        if not panel.is_visible():
            open_scheduling(page)
        reads_settled(page, on_its_way)
        again = _undo(panel) if name == 'Undo' else panel.get_by_role('button', name=re.compile('^Apply(ing)? 1 change'))
        expect(again).to_be_visible()
        busy = again.get_attribute('aria-busy')
        again.click(force=True)
        page.evaluate(FRAMES)
        held.release('**/api/commands')
        reads_settled(page)
        assert [k for k, _ in own(sent)] == [kind], sent
        assert busy == 'true'


@pytest.mark.parametrize('name', ['Stop and keep best', 'Apply 1 change'])
def test_enter_while_space_is_held_acts_once_and_leaves_nothing_held(browser, cp_server, h, name):
    """Enter presses the focused button at once; the Space let go after it neither acts a second time nor keeps the page."""
    with (searching if name == 'Stop and keep best' else finished)(browser, cp_server, h, 'keyboard') as opened:
        page = opened[0]
        button = page.locator('#auto-panel').get_by_role('button', name=name, exact=True)
        expect(button).to_be_enabled(timeout=15000)
        if name == 'Apply 1 change':
            reads_settled(page)
        sent = commands(page)
        press = Press(page, 'keyboard', button)
        page.keyboard.press('Enter')
        page.evaluate(FRAMES)
        press.release()
        page.evaluate(FRAMES)
        if name == 'Stop and keep best':
            expect(page.locator('dialog[open]')).to_have_count(1)
            expect(page.get_by_role('dialog', name=name, exact=True)).to_be_visible()
            assert own(sent) == [], sent
        else:
            wait_until(page, lambda: sent, 'Enter sent nothing')
            reads_settled(page)
            assert [k for k, _ in own(sent)] == ['generation.apply'], sent
        assert not page.evaluate("async () => (await importBundle('dom.js')).pressing(document.body)")


@pytest.mark.parametrize('pointer', INPUTS)
def test_review_opens_its_run_when_a_finished_check_redraws_the_panel_during_the_press(browser, cp_server, h, pointer):
    with finished(browser, cp_server, h, pointer) as (page, panel, w):
        review = panel.get_by_role('button', name='Review latest result', exact=True)
        expect(review).to_be_visible(timeout=15000)
        reads_settled(page)
        reads = news(page, h, w)
        press = Press(page, pointer, review)
        reads.deliver_in_press()
        reads.let_go(press)
        expect(page.get_by_role('dialog', name=re.compile('^Auto-schedule results'))).to_have_count(1)


@pytest.mark.parametrize('pointer', INPUTS)
def test_continue_opens_its_dialog_when_a_finished_check_redraws_the_panel_during_the_press(browser, cp_server, h, pointer):
    w, _ = needs_more_time_run(h, 'Continue held')
    context, page = sign_in(browser, cp_server, 'coordinator', viewport=DESK, has_touch=pointer == 'touch')
    try:
        open_rota(page, w['id'])
        open_scheduling(page)
        go = page.locator('#auto-panel [data-run-continue]')
        expect(go).to_be_visible()
        reads_settled(page)
        reads = news(page, h, w)
        press = Press(page, pointer, go)
        reads.deliver_in_press()
        reads.let_go(press)
        expect(page.get_by_role('dialog', name='Continue auto-schedule', exact=True)).to_have_count(1)
    finally:
        context.close()


@pytest.mark.parametrize('pointer', ['mouse', 'touch'])
def test_apply_only_ever_applies_the_result_shown(browser, cp_server, h, pointer):
    """Another run of the rota finishes while Apply is held: the press is for the result on screen, never for the newer one."""
    with finished(browser, cp_server, h, pointer) as (page, panel, w):
        apply = panel.get_by_role('button', name='Apply 1 change', exact=True)
        expect(apply).to_be_enabled(timeout=15000)
        reads_settled(page)
        shown = h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'][0]['id']
        sent = commands(page)
        reads = news(page, h, w, 'generation')
        press = Press(page, pointer, apply)
        newer = h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'][0]
        assert newer['id'] != shown
        reads.deliver_in_press()
        reads.let_go(press)
        wait_until(page, lambda: sent, 'the press was lost', 15)
        reads_settled(page)
        assert own(sent) == [('generation.apply', shown)], sent
        # The server refuses a result a newer run replaced, and the page says so: nothing was applied.
        expect(page.locator('#toast-tray .toast').filter(has_text='A newer run replaced this one. Review the latest run.')).to_be_visible()
        assert h.get('coordinator', '/api/jobs/' + newer['id'])['job']['status'] == newer['status']
