"""A press in the Auto-schedule panel is for the run it began on. The panel draws its buttons again when a job changes, and
a touch let go then reaches the button drawn in that place: it must never apply, stop or start a run nobody chose.

Every redraw is forced while the button is down, from answers read before the press. The panel waits for a press, but not
longer than its limit (dom.ts HOLD_LIMIT): `replaced` lets that time pass, so the button goes while it is still held down.
One page takes mouse, touch and keys in turn, so each journey signs in once."""
import json
import re
from contextlib import contextmanager

import pytest
from playwright.sync_api import expect

from apps.worker.main import process_one
from packages.contracts.schemas import AUTO_SCHEDULE_LIMITS
from packages.domain.time import now as clock_now
from .test_browser import browser, live_server, open_rota, open_scheduling, reads_settled, sign_in, wait_until  # noqa: F401
from .test_browser_autoschedule_stop import _stopped
from .test_browser_cp_sat import _apply, cp_server  # noqa: F401

pytestmark = pytest.mark.browser
KEYS = {'enter': 'Enter', 'space': 'Space'}
HELD = ['touch', 'mouse', 'pen', 'space']  # Enter clicks when it goes down: its press is over before any redraw
NEWER = 'A newer run replaced this one. Look at it before you apply.'
CHANGED = 'The panel changed while you pressed · nothing was done.'
CEILING = AUTO_SCHEDULE_LIMITS['default_max_minutes']
JOBS = re.compile(r'/api/jobs(\?|/[^/?]+(/status)?(\?|$))')


class Press:
    """One press held down on `button` until `release`."""
    def __init__(self, page, pointer, button):
        self.page, self.pointer = page, pointer
        button.evaluate("""async n => {
            await Promise.all((n.closest('.auto-panel') || n).getAnimations({subtree: true})
                .filter(a => a.effect.getTiming().iterations !== Infinity).map(a => a.finished.catch(() => {})));
            n.scrollIntoView({block: 'nearest', behavior: 'instant'});
            window.pressedButton = n; window.pressedOn = false;
            for (const t of ['pointerdown', 'keydown']) addEventListener(t, e => {window.pressedOn = n.contains(e.target);}, {capture: true, once: true});}""")
        self.at = button.evaluate("n => {const r = n.getBoundingClientRect(); return {x: r.left + r.width / 2, y: r.top + r.height / 2};}")
        self.cdp = page.context.new_cdp_session(page)
        if pointer in KEYS:
            button.focus()
            page.keyboard.down(KEYS[pointer])
        elif pointer == 'mouse':
            page.mouse.move(self.at['x'], self.at['y'])
            page.mouse.down()
        elif pointer == 'pen':
            self.pen('mouseMoved', 0)
            self.pen('mousePressed', 1)
        else:
            self.touch('touchStart', [self.at])
        assert page.evaluate('window.pressedOn'), 'the press did not land on the button'

    def touch(self, kind, points):
        self.cdp.send('Input.dispatchTouchEvent', {'type': kind, 'touchPoints': points})

    def pen(self, kind, buttons):
        self.cdp.send('Input.dispatchMouseEvent', {'type': kind, **self.at, 'pointerType': 'pen', 'buttons': buttons,
                                                   **({} if kind == 'mouseMoved' else {'button': 'left', 'clickCount': 1})})

    def waited_for(self):
        """The panel has read what it would draw, and waits for this press."""
        wait_until(self.page, lambda: self.page.evaluate("async () => (await importBundle('dom.js')).behind.size > 0"), 'the panel never waited for the press')
        assert self.page.evaluate('window.pressedButton.isConnected')

    def replaced(self):
        if self.pointer != 'enter':
            assert self.page.evaluate('window.pressedButton.isConnected'), 'the panel did not wait for the press'
            self.page.clock.run_for(5000)
        self.page.wait_for_function('() => !window.pressedButton.isConnected', polling='raf')

    def release(self):
        if self.pointer in KEYS:
            self.page.keyboard.up(KEYS[self.pointer])
        elif self.pointer == 'mouse':
            self.page.mouse.up()
        elif self.pointer == 'pen':
            self.pen('mouseReleased', 0)
        else:
            self.touch('touchEnd', [])


class Jobs:
    """The rota's jobs as the panel reads them. `running` (a job id) is shown searching. `hold` keeps the panel's next
    read back; `draw` answers it, and each read it leads to, at once from what the server held when `hold` was called."""
    def __init__(self, page, h, w):
        self.page, self.h, self.w = page, h, w
        self.running, self.held, self.answers, self.mark, self.minutes = None, None, None, 0, 2
        page.route(JOBS, self.answer)

    def read(self):
        jobs = self.list()
        return jobs, {j['id']: self.one(j['id']) for j in jobs['jobs']}

    def list(self):
        jobs = self.h.get('coordinator', '/api/jobs?workspace_id=' + self.w['id'])
        for job in jobs['jobs']:
            self.mark_drawn(job)
        return jobs

    def one(self, id):
        full = self.h.get('coordinator', '/api/jobs/' + id)
        self.mark_drawn(full['job'])
        return full

    def mark_drawn(self, job):
        job['drawn'] = self.mark  # a field nobody reads: the list has changed, so the panel is drawn again
        if job['id'] == self.running:
            job.update(status='running', result=None, started_at=clock_now().isoformat(), search_control={'minutes': self.minutes},
                       progress={'stage': 'improving', 'elapsed_seconds': 8, 'search_started_seconds': 4})

    def answer(self, route):
        if self.held is not None:
            self.held.append(route)
        else:
            self.fulfil(route, self.answers)

    def fulfil(self, route, answers):
        """From `answers`, or (none) what the server has now: only what is asked for, or the panel waits for reads of its other runs."""
        found = re.search(r'/api/jobs/([^/?]+)', route.request.url)
        if found and answers and found[1] not in answers[1]:
            return route.fallback()
        body = (answers[1][found[1]] if answers else self.one(found[1])) if found else answers[0] if answers else self.list()
        route.fulfill(status=200, content_type='application/json', body=json.dumps(body))

    def wake(self):
        self.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")  # back on the tab: the panel reads

    def hold(self):
        self.mark += 1
        self.held = []
        self.wake()
        wait_until(self.page, lambda: self.held, 'the panel read no jobs')
        self.answers = self.read()

    def draw(self):
        held, self.held = self.held, None
        for route in held:
            self.fulfil(route, self.answers)


def commands(page):
    """The commands the page sends from now on, without the page's own rota checks."""
    sent = []

    def seen(request):
        if request.method == 'POST' and request.url.endswith('/api/commands'):
            body = request.post_data_json
            payload = body.get('payload') or {}
            if payload.get('kind') != 'validation':
                sent.append((body['kind'], payload.get('job_id') or body.get('target_id')))
    page.on('request', seen)
    return sent


def new_run(h, w, finish=True, kind='generation'):
    h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': kind}, revision=h.detail(w)['workspace']['revision'])
    if finish:
        assert process_one(h.app.state.engine)
    return h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'][0]


def runs(h, w):
    """Every auto-schedule run of the rota, with its state."""
    return {j['id']: (j['status'], j['revision']) for j in h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs'] if j['kind'] == 'generation'}


@contextmanager
def opened(browser, cp_server, h, searching=False, unscored=False):
    """The panel open on a run: finished with one change to apply, or (`searching`) shown while it searches. `unscored`: it
    stopped before its score was calculated, so it can also be continued."""
    w = h.shift(h.workspace('Press and run'), start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    run = (_stopped(h, w, 'operator_stop') if unscored else new_run(h, w))['id']
    context, page = sign_in(browser, cp_server, 'coordinator', viewport={'width': 1440, 'height': 1000}, has_touch=True)
    try:
        jobs = Jobs(page, h, w)
        jobs.running = run if searching else None
        open_rota(page, w['id'])
        panel = page.locator('#auto-panel')
        if searching:  # a run going opens the panel by itself: a press on its button now could close it
            expect(panel).to_be_visible(timeout=15000)
        else:
            open_scheduling(page)
        expect(button(panel, 'Stop and keep best' if searching else 'Apply 1 change')).to_be_enabled(timeout=15000)
        if not searching:
            reads_settled(page)
        yield page, panel, w, run, jobs
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def button(panel, name):
    return panel.get_by_role('button', name=name, exact=True)


def refused(page, h, w, sent, before, words, press):
    """The press said why it did nothing; nothing was opened, sent or changed."""
    toast = page.locator('.toast').filter(has_text=words)
    try:
        expect(toast).to_have_count(1)
        expect(page.locator('.toast').filter(has_text=re.compile('while you pressed|A newer run replaced'))).to_have_count(1)  # one press, one sentence
    finally:
        reads_settled(page)
        asked = page.locator('dialog[open], #auto-panel .armed').count()
        assert (sent, runs(h, w), asked) == ([], before, 0), press.pointer
    toast.get_by_role('button', name='Dismiss message').click()
    expect(toast).to_have_count(0)


def test_apply_let_go_on_a_newer_run_sends_nothing(browser, cp_server, h):
    with opened(browser, cp_server, h) as (page, panel, w, run, jobs):
        sent = commands(page)
        for pointer in HELD:
            new_run(h, w)
            jobs.hold()
            before = runs(h, w)
            press = Press(page, pointer, button(panel, 'Apply 1 change'))
            jobs.draw()
            press.replaced()
            press.release()
            refused(page, h, w, sent, before, NEWER, press)
            expect(button(panel, 'Apply 1 change')).to_be_enabled()  # the newer run, there to be looked at


def test_apply_let_go_on_run_auto_schedule_starts_no_run(browser, cp_server, h):
    with opened(browser, cp_server, h) as (page, panel, w, run, jobs):
        sent = commands(page)
        for pointer in HELD:
            new_run(h, w, kind='validation')  # a finished check takes the result's place: the footer offers Run
            jobs.hold()
            before = runs(h, w)
            press = Press(page, pointer, button(panel, 'Apply 1 change'))
            jobs.draw()
            press.replaced()
            button(panel, 'Run auto-schedule').wait_for()
            press.release()
            refused(page, h, w, sent, before, CHANGED, press)
            new_run(h, w)
            jobs.answers = None
            jobs.wake()
            expect(button(panel, 'Apply 1 change')).to_be_enabled(timeout=15000)


@pytest.mark.parametrize('pointer', [*HELD, 'enter'])
def test_apply_let_go_on_the_same_run_drawn_again_applies_it_once(browser, cp_server, h, pointer):
    with opened(browser, cp_server, h) as (page, panel, w, run, jobs):
        jobs.hold()
        sent = commands(page)
        press = Press(page, pointer, button(panel, 'Apply 1 change'))
        jobs.draw()
        if pointer != 'enter':
            press.waited_for()
        press.release()
        wait_until(page, lambda: sent, 'the press was lost', 15)
        reads_settled(page)
        assert sent == [('generation.apply', run)]


def test_a_press_the_browser_loses_in_a_redraw_says_so(browser, cp_server, h):
    """A press held until its button was replaced gives no button a click, even for the same run, and says so by touch too."""
    with opened(browser, cp_server, h) as (page, panel, w, run, jobs):
        sent, before = commands(page), runs(h, w)
        for pointer in HELD:
            jobs.hold()
            press = Press(page, pointer, button(panel, 'Apply 1 change'))
            jobs.draw()
            press.replaced()
            press.release()
            refused(page, h, w, sent, before, CHANGED, press)


def test_a_run_control_let_go_on_a_newer_run_leaves_it_alone(browser, cp_server, h):
    with opened(browser, cp_server, h, searching=True) as (page, panel, w, run, jobs):
        sent = commands(page)
        for name, pointer in [(n, p) for n in ('Stop and keep best', 'Add 5 min', 'Cancel auto-schedule') for p in HELD]:
            if 'queued' in {state for state, _ in runs(h, w).values()}:
                assert process_one(h.app.state.engine)  # the run shown ends, and another begins
            newer = new_run(h, w, finish=False)['id']
            shown, jobs.running = jobs.running, None
            jobs.hold()
            jobs.running = newer
            after, before = jobs.read(), runs(h, w)
            assert shown != newer
            press = Press(page, pointer, button(panel, name))
            jobs.draw()
            press.replaced()
            jobs.answers = after
            jobs.wake()
            button(panel, name).wait_for()
            press.release()
            refused(page, h, w, sent, before, CHANGED, press)


@pytest.mark.parametrize('pointer', HELD)
def test_add_time_counts_when_its_words_change_for_the_same_run_during_the_press(browser, cp_server, h, pointer):
    """Someone else's added time leaves room for 3 minutes, so "Add 5 min" becomes "Add 3 min" under the press."""
    with opened(browser, cp_server, h, searching=True) as (page, panel, w, run, jobs):
        sent = commands(page)
        jobs.hold()
        jobs.minutes = CEILING - 3
        jobs.answers = jobs.read()
        press = Press(page, pointer, button(panel, 'Add 5 min'))
        jobs.draw()
        press.waited_for()
        press.release()
        expect(page.get_by_role('dialog', name='Add search time', exact=True)).to_have_count(1)
        assert page.locator('dialog[open]').count() == 1 and sent == []
        expect(panel.get_by_role('button', name='Add 3 min', exact=True, include_hidden=True)).to_have_count(1)
        expect(page.locator('.toast').filter(has_text='while you pressed')).to_have_count(0)


@pytest.mark.parametrize('name,title,confirm', [('Stop and keep best', 'Stop and keep best', 'Stop and keep best'), ('Add 5 min', 'Add search time', 'Add time')])
def test_a_run_control_confirmed_after_a_newer_run_began_sends_nothing(browser, cp_server, h, name, title, confirm):
    with opened(browser, cp_server, h, searching=True) as (page, panel, w, run, jobs):
        jobs.hold()  # the panel stands still while the dialog is opened
        button(panel, name).press('Enter')
        dialog = page.get_by_role('dialog', name=title, exact=True)
        dialog.get_by_label('Reason', exact=True).fill('Good enough')
        jobs.running = None
        newer = new_run(h, w, finish=False)['id']
        jobs.answers = jobs.read()
        jobs.draw()
        expect(panel.get_by_role('button', name='Stop and keep best', exact=True, include_hidden=True)).to_have_count(0)
        jobs.running, jobs.answers = newer, None
        jobs.wake()
        expect(panel.get_by_role('button', name='Stop and keep best', exact=True, include_hidden=True)).to_have_count(1)
        before, sent = runs(h, w), commands(page)
        dialog.get_by_role('button', name=confirm, exact=True).click()
        expect(page.get_by_text('The panel now shows another run · nothing was done.').first).to_be_visible()
        assert sent == [] and runs(h, w) == before


def test_continue_let_go_on_a_newer_run_starts_nothing(browser, cp_server, h):
    with opened(browser, cp_server, h, unscored=True) as (page, panel, w, run, jobs):
        sent = commands(page)
        more = panel.locator('[data-run-continue]')
        for pointer in HELD:
            expect(more).to_be_enabled(timeout=15000)
            reads_settled(page)
            new_run(h, w)
            jobs.hold()
            before = runs(h, w)
            press = Press(page, pointer, more)
            jobs.draw()
            press.replaced()
            press.release()
            refused(page, h, w, sent, before, CHANGED, press)
            expect(more).to_have_count(0)  # the newer run has its score
            _stopped(h, w, 'operator_stop')
            jobs.answers = None
            jobs.wake()


def test_continue_confirmed_after_a_newer_run_began_starts_nothing(browser, cp_server, h):
    with opened(browser, cp_server, h, unscored=True) as (page, panel, w, run, jobs):
        jobs.hold()  # the panel stands still while the dialog is opened
        panel.locator('[data-run-continue]').press('Enter')
        dialog = page.get_by_role('dialog', name='Continue auto-schedule', exact=True)
        dialog.get_by_label('Reason', exact=True).fill('Finish the score')
        new_run(h, w)
        jobs.answers = jobs.read()
        jobs.draw()
        expect(panel.locator('[data-run-continue]')).to_have_count(0)
        before, sent = runs(h, w), commands(page)
        dialog.get_by_role('button', name='Continue', exact=True).click()
        expect(page.get_by_text('The panel now shows another run · nothing was done.').first).to_be_visible()
        assert sent == [] and runs(h, w) == before


def test_continue_of_the_run_shown_continues_that_run(browser, cp_server, h):
    with opened(browser, cp_server, h, unscored=True) as (page, panel, w, run, jobs):
        sent = commands(page)
        panel.locator('[data-run-continue]').click()
        dialog = page.get_by_role('dialog', name='Continue auto-schedule', exact=True)
        dialog.get_by_label('Reason', exact=True).fill('Finish the score')
        dialog.get_by_role('button', name='Continue', exact=True).click()
        wait_until(page, lambda: sent, 'Continue was not sent')
        assert sent == [('job.continue', run)]


def test_cancel_still_asks_first(browser, cp_server, h):
    with opened(browser, cp_server, h, searching=True) as (page, panel, w, run, jobs):
        sent = commands(page)
        cancel = panel.locator('.run-cancel')
        jobs.hold()
        press = Press(page, 'mouse', cancel)
        jobs.draw()
        press.release()
        expect(cancel).to_contain_text('Discard this run?')
        assert sent == []
        cancel.click()
        wait_until(page, lambda: sent, 'Cancel was not sent')
        assert sent == [('job.cancel', run)]


@pytest.mark.parametrize('before', ['nothing', 'a press that slid off', 'a press the browser took', 'a press the window lost'])
def test_a_click_without_a_press_works(browser, cp_server, h, before):
    """Assistive technology clicks without a press; an earlier press that came to nothing is forgotten."""
    with opened(browser, cp_server, h) as (page, panel, w, run, jobs):
        sent = commands(page)
        if before != 'nothing':
            press = Press(page, 'touch' if 'took' in before else 'mouse', button(panel, 'Review latest result'))
            if 'slid' in before:
                page.mouse.move(5, 5)
                page.mouse.up()
            elif 'took' in before:
                press.touch('touchCancel', [])
            else:
                page.evaluate("window.dispatchEvent(new Event('blur'))")
        button(panel, 'Apply 1 change').evaluate('n => n.click()')
        wait_until(page, lambda: sent, 'the click was lost', 15)
        assert sent == [('generation.apply', run)]


def test_undo_let_go_on_a_panel_drawn_again_is_for_its_own_run(browser, cp_server, h):
    with opened(browser, cp_server, h) as (page, panel, w, run, jobs):
        _apply(page, h, panel, 'Apply 1 change')
        undo = panel.get_by_role('button', name=re.compile('^Undo Auto-schedule '))
        expect(undo).to_be_enabled(timeout=15000)
        reads_settled(page)
        jobs.hold()
        sent = commands(page)
        press = Press(page, 'touch', undo)
        jobs.draw()
        press.release()
        wait_until(page, lambda: sent, 'the press was lost', 15)
        reads_settled(page)
        assert [kind for kind, _ in sent] == ['workspace.undo']
