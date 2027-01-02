"""A button pressed while its place is drawn again: the press that began on it still counts, once, with a mouse, a finger
or the keyboard. A hold always ends, and what stands still meanwhile never passes for the current state.
(Messages: test_browser_toasts.py; the top bar: test_browser_publish_press.py; the Auto-schedule panel:
test_browser_autoschedule_held_press.py.)"""
import re
from contextlib import contextmanager

import pytest
from playwright.sync_api import expect

from .test_browser import browser, holding, live_server, navigate, open_config, open_rota, open_scheduling, pause_clock, reads_settled, reads_settled_in_press, reconnect, route_fetch, save_dialog, sign_in, step_clock, wait_held, wait_until  # noqa: F401
from .test_browser_autoschedule_budget import needs_more_time_job, needs_more_time_run
from .test_browser_autoschedule_held_press import ENDS as PANEL_ENDS, FRAMES, INPUTS, Press, finished
from .test_browser_autoschedule_state import one_pulse
from .test_browser_autoschedule_review import _seed_sunday_and_monday
from .test_browser_cp_sat import cp_server  # noqa: F401
from .test_browser_fe_c8 import end_permission, self_approval
from .test_browser_message_room import SAY, box, home_drawn, on_phone
from .test_browser_others_changes import refusal, rota_reads, unlisted
from .test_browser_panel_slot import open_session_panel
from .test_browser_published_currency import NEWER, amending, duty, week  # noqa: F401
from .test_browser_published_refresh import DAYS, FAILURES, my_duties, refusal as answers, settle
from .test_browser_requests import day as on_day
from .test_browser_publish_press import EVENTS, PULSE, live_change
from .test_browser_session_address import FRAMES as WATCHED, desk, rota  # noqa: F401
from .test_browser_typed_session import edit_first, edit_second

pytestmark = pytest.mark.browser


@pytest.mark.parametrize('pointer', ['mouse', 'touch', 'keyboard'])
def test_a_side_panels_button_counts_when_a_save_elsewhere_redraws_the_page_during_the_press(browser, live_server, h, pointer):
    w = h.shift(h.workspace('Held side panel'), people=h.seed['people'][:1])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', has_touch=pointer == 'touch')
    try:
        reads_settled(page)
        with holding(page) as held:
            held.hold(EVENTS)  # the page's own stream brings the save when the test says so
            page.reload()
            panel = open_session_panel(page, w)
            panel.get_by_role('button', name='Whole session').click()
            edit = page.locator('.wk-panel').get_by_role('button', name='Edit session', exact=True)
            expect(edit).to_be_visible()
            reads_settled(page)
            wait_held(page, held[EVENTS])
            press = Press(page, pointer, edit)
            pause_clock(page)  # the press never lasts as long as its limit, however slow the save and the reads are
            h.shift(w, start='2026-10-07T08:00:00+02:00', end='2026-10-07T12:00:00+02:00', people=[])
            held[EVENTS].pop().fulfill(status=200, content_type='text/event-stream', body=live_change(page, h, w))
            wait_until(page, lambda: page.locator('body.page-behind').count() or step_clock(page), 'the redraw never waited for the press')
            press.release()
            page.clock.resume()
            expect(page.locator('.dock-panel').get_by_role('heading', name='Edit session and participants')).to_have_count(1)
    finally:
        context.close()


def read_again(page):
    """Back on the tab, the open panel reads its jobs and draws itself again, while a button is held down. The page's clock
    stands still from here, so the press never lasts as long as its limit, however slow the server is."""
    pause_clock(page)
    with page.expect_response(lambda r: '/api/jobs?workspace_id=' in r.url):
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    reads_settled_in_press(page)


def posted(page):
    """The commands the page sends from now on, each as its kind (a run or a check by which it is) and target."""
    sent = []
    page.on('request', lambda r: r.method == 'POST' and r.url.endswith('/api/commands')
            and sent.append((r.post_data_json['payload'].get('kind') if r.post_data_json['kind'] == 'job.create' else r.post_data_json['kind'],
                             r.post_data_json.get('target_id'))))
    return sent


@pytest.mark.parametrize('pointer', ['mouse', 'touch', 'keyboard'])
@pytest.mark.parametrize('name,kind', [('Run auto-schedule', 'generation'), ('Check the whole rota', 'validation')])
def test_an_auto_schedule_button_sends_its_command_once_when_the_panel_reads_again_during_the_press(browser, cp_server, h, name, kind, pointer):
    w = _seed_sunday_and_monday(h, 'Held panel')
    context, page = sign_in(browser, cp_server, 'coordinator', viewport={'width': 1440, 'height': 1000}, has_touch=pointer == 'touch', route=f"planner/{w['id']}")
    try:
        open_scheduling(page)
        panel = page.locator('#auto-panel')
        button = panel.get_by_role('button', name=name, exact=True)
        expect(button).to_be_enabled(timeout=15000)
        reads_settled(page)
        sent = posted(page)
        press = Press(page, pointer, button)
        read_again(page)
        press.release()
        page.clock.resume()
        wait_until(page, lambda: sent, 'the press was lost', 15)
        reads_settled(page)
        # After a change the page starts its own check: that is no second press.
        own = ('generation', 'generation.apply', 'workspace.undo') + (('validation',) if kind == 'validation' else ())
        assert [k for k, _ in sent if k in own] == [kind], sent
    finally:
        context.close()


@pytest.mark.parametrize('pointer', ['mouse', 'touch', 'keyboard'])
def test_continue_never_continues_another_run_that_took_its_place_during_the_press(browser, cp_server, h, pointer):
    workspace, first = needs_more_time_run(h, 'Continue replaced')
    context, page = sign_in(browser, cp_server, 'coordinator', viewport={'width': 1440, 'height': 900}, has_touch=pointer == 'touch', route=f"planner/{workspace['id']}")
    try:
        open_scheduling(page)
        go = page.locator('#auto-panel [data-run-continue]')
        expect(go).to_be_visible()
        reads_settled(page)
        sent = posted(page)
        press = Press(page, pointer, go)
        second = needs_more_time_job(h, workspace)
        read_again(page)
        press.release()
        page.clock.resume()
        page.evaluate(FRAMES)
        dialog = page.get_by_role('dialog', name='Continue auto-schedule', exact=True)
        if dialog.count():  # the run pressed: the server says it was replaced, or the page does once it shows the other run
            dialog.get_by_label('Reason', exact=True).fill('The run I pressed')
            dialog.get_by_role('button', name='Continue', exact=True).click()
            refused = page.get_by_text('The panel now shows another run · nothing was done.')
            wait_until(page, lambda: sent or refused.count(), 'Continue neither asked the server nor said why not')
        else:  # nothing ran in its place, and the person is told
            expect(page.locator('#toast-tray .toast')).not_to_have_count(0)
        assert second['id'] not in [target for _, target in sent], sent
        assert not sent or sent[0][1] == first['id'], sent
    finally:
        context.close()


@pytest.mark.parametrize('pointer', ['mouse', 'touch', 'keyboard'])
@pytest.mark.parametrize('replaced', ['the same button', "another rota's button"])
def test_a_top_bar_press_acts_once_on_its_own_button_only(browser, live_server, h, replaced, pointer):
    """The top bar is drawn again at once, so its press moves to the same button drawn again. After a touch the browser
    also sends a click of its own, to whatever lies there: that is no second press, and none of another rota's button."""
    context, page = sign_in(browser, live_server, 'admin', has_touch=pointer == 'touch', route='configuration')
    try:
        open_config(page, 'Department details')
        page.evaluate("""async () => {const {keepPresses} = await importBundle('dom.js'); window.ran = []; window.taps = 0;
            addEventListener('click', e => {if (e.isTrusted) window.taps++;}, true);
            window.draw = (key, run) => {const bar = document.createElement('div'), b = document.createElement('button');
                bar.id = 'test-bar'; b.textContent = 'Undo last edit'; b.addEventListener('click', () => {window.ran.push(run);});
                for (const [k, v] of Object.entries({position: 'fixed', top: '300px', left: '500px', 'z-index': '9000'})) bar.style.setProperty(k, v);
                bar.append(b); keepPresses(bar, () => key);
                const old = document.querySelector('#test-bar'), had = old?.contains(document.activeElement);
                if (old) old.replaceWith(bar); else document.body.append(bar);
                if (had) b.focus();};
            draw('rota-a', 'first');}""")
        press = Press(page, pointer, page.locator('#test-bar button'))
        page.evaluate("same => draw(same ? 'rota-a' : 'rota-b', 'second')", replaced == 'the same button')
        press.release()
        said = page.locator('#toast-tray .toast').filter(has_text='The page changed while you pressed, so nothing was done.')
        if replaced == 'the same button':
            page.wait_for_function('() => window.ran.length')
            expect(said).to_have_count(0)
        else:
            expect(said).to_be_visible()
        if pointer == 'touch':  # the browser's own click for the touch has come (seen before anyone can stop it)
            page.wait_for_function('() => window.taps')
        assert page.evaluate('window.ran') == (['second'] if replaced == 'the same button' else [])
        # The next press is the button's own.
        page.locator('#test-bar button').click()
        assert page.evaluate('window.ran') == (['second', 'second'] if replaced == 'the same button' else ['second'])
    finally:
        context.close()


def test_a_second_finger_leaves_the_first_ones_press_alone(browser, live_server, h):
    """One finger holds a message's Undo, another goes down on the page and up again: the message stays under the first
    finger, and its letting go still counts, once."""
    context, page = sign_in(browser, live_server, 'admin', has_touch=True, route='configuration')
    try:
        open_config(page, 'Department details')
        page.evaluate("""async () => {const {notify} = await importBundle('dom.js'); window.ran = 0;
            notify('Newest saved.', 'info', {label: 'Undo', run: () => {window.ran++;}});}""")
        undo = page.locator('#toast-tray .toast').get_by_role('button', name='Undo', exact=True)
        undo.evaluate("n => Promise.allSettled(n.closest('.toast').getAnimations().map(a => a.finished))")
        box = undo.bounding_box()
        fire = """(n, [type, id, x, y]) => {n.dispatchEvent(new PointerEvent(type, {pointerId: id, pointerType: 'touch', bubbles: true,
            clientX: x, clientY: y, button: 0, isPrimary: id === 11}));}"""
        x, y = box['x'] + 5, box['y'] + 5
        undo.evaluate(fire, ['pointerdown', 11, x, y])
        other = page.get_by_role('button', name='Inbox', exact=True)
        other.evaluate(fire, ['pointerdown', 12, 5, 5])
        other.evaluate(fire, ['pointerup', 12, 5, 5])
        page.evaluate("""() => {const p = document.createElement('aside'); p.className = 'side-panel';
            for (const [k, v] of Object.entries({position: 'fixed', top: '60px', right: '0', bottom: '0', width: '420px'})) p.style.setProperty(k, v);
            document.body.append(p);}""")
        page.clock.run_for(400)  # the second finger's press has ended
        page.evaluate(FRAMES)
        assert undo.bounding_box() == box
        # A dialog takes the messages along: the first finger's press moves with its own button.
        page.evaluate("""async () => {const {showDialog, notify} = await importBundle('dom.js');
            showDialog('Something else', '', body => body.append('Text')); notify('Another message.', 'info');}""")
        undo.evaluate(fire, ['pointerup', 11, x, y])
        page.evaluate(FRAMES)
        assert page.evaluate('window.ran') == 1
    finally:
        context.close()


ACCOUNT, LISTED = '**/api/me', '**/api/self-approval'
COVERAGE = re.compile(r'/api/publications/[^/]+/coverage')
DUTY = '.wk-grid button.pchip'


@contextmanager
def late_cover(browser, live_server, h, pointer):
    """The published week with its cover still being read: `draw()` lets the answer in, which draws the week again. The
    answer has news: one that only repeats the check stored at publication leaves the week as it is."""
    people = h.seed['people'][:2]
    w = h.workspace('Published week', '2026-10-11', '2026-10-18')
    for day in range(11, 15):
        w = h.shift(w, start=f'2026-10-{day}T08:00:00+03:00', end=f'2026-10-{day}T12:00:00+03:00', people=[people[day % 2]])['workspace']
    h.publish(w)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900}, has_touch=pointer == 'touch')
    try:
        reads_settled(page)
        with holding(page) as held:
            page.evaluate("location.hash = '#schedule/week/2026-10-11?edit=none'")
            reads_settled(page)
            held.hold(COVERAGE)
            page.reload()
            duty = page.locator(DUTY).nth(3)
            expect(duty).to_be_visible()
            wait_held(page, held[COVERAGE])
            reads_settled(page, held[COVERAGE])

            def draw():
                with page.expect_response(COVERAGE) as reply:
                    while held[COVERAGE]:
                        route = held[COVERAGE].pop()
                        response = route_fetch(route)
                        route.fulfill(response=response, json={**response.json(), 'rules_note': 'Synthetic note.'})
                    held.release(COVERAGE)
                reply.value.finished()
                reads_settled(page)
            yield page, duty, draw
    finally:
        context.close()


@pytest.mark.parametrize('pointer', INPUTS)
def test_a_duty_of_the_published_week_opens_when_the_late_cover_redraws_the_week_during_the_press(browser, live_server, h, pointer):
    with late_cover(browser, live_server, h, pointer) as (page, duty, draw):
        node = duty.element_handle()
        press = Press(page, pointer, duty)
        draw()
        assert node.evaluate('n => n.isConnected')  # the week stands still under the press
        press.release()
        expect(page.locator('.dock-panel')).to_have_count(1)
        page.wait_for_function('n => !n.isConnected', arg=node)  # and is then drawn, once
        expect(page.locator('.dock-panel')).to_have_count(1)


def _slides_off(page, press):
    press.touch('touchMove', [{'x': press.x + 150, 'y': press.y + 80}])
    press.touch('touchEnd', [])


PAGE_ENDS = {
    **PANEL_ENDS,
    'the finger slid off': ('touch', _slides_off),
    'a dialog opened': ('mouse', lambda page, press: page.evaluate("""async () => {const {showDialog} = await importBundle('dom.js');
        showDialog('Something else', '', body => body.append('Text'));}""")),
    'the browser opened its own menu': ('mouse', lambda page, press: page.evaluate("document.querySelector('[data-test-held]').dispatchEvent(new MouseEvent('contextmenu', {bubbles: true, cancelable: true}))")),
    'a drag took the press': ('mouse', lambda page, press: page.evaluate("document.querySelector('[data-test-held]').dispatchEvent(new Event('dragstart', {bubbles: true}))")),
    'the button was removed': ('mouse', lambda page, press: page.evaluate("document.querySelector('[data-test-held]').remove()")),
}


@pytest.mark.parametrize('end', PAGE_ENDS)
def test_a_press_never_holds_the_page_back_for_good(browser, live_server, h, end):
    pointer, let_go = PAGE_ENDS[end]
    with late_cover(browser, live_server, h, pointer) as (page, duty, draw):
        week = page.locator('.wk-grid').first.element_handle()
        press = Press(page, pointer, duty)
        draw()
        assert week.evaluate('n => n.isConnected')  # held
        expect(page.locator('body.page-behind')).to_have_count(1)
        let_go(page, press)
        if end == 'a dialog opened':  # a page is never redrawn behind an open dialog: it stays marked, and is drawn after it
            page.get_by_role('button', name='Close dialog', exact=True).click()
        page.wait_for_function('n => !n.isConnected', arg=week)
        expect(page.locator('body.page-behind')).to_have_count(0)
        assert page.locator('.dock-panel').count() == 0  # nothing is pressed for the person


def test_a_press_let_go_after_the_time_limit_says_why_nothing_happened(browser, live_server, h):
    with late_cover(browser, live_server, h, 'mouse') as (page, duty, draw):
        node = duty.element_handle()
        press = Press(page, 'mouse', duty)
        draw()
        page.clock.run_for(5000)
        page.wait_for_function('n => !n.isConnected', arg=node)
        press.release()
        expect(page.locator('#toast-tray .toast').filter(has_text='The page changed while you pressed, so nothing was done.')).to_be_visible()
        assert page.locator('.dock-panel').count() == 0


WHY = 'The page is being updated. Try again in a moment.'
SUBMIT = 'Submit for review…'


class Checked:
    """A checked draft with its Submit open, and the live updates that reach its page when the test says so."""
    def __init__(self, page, h, w, held):
        self.page, self.h, self.w, self.held, self.id = page, h, w, held, w['id']
        self.reads = re.compile(r'/api/workspaces/' + w['id'] + r'(\?|$)')
        self.submit = page.get_by_role('button', name=SUBMIT, exact=True)
        self.duty = page.locator(DUTY).first
        self.updating = page.locator('.app-footer .footer-updating')
        self.why = page.locator('#toast-tray .toast').filter(has_text=WHY)

    def open(self, saved=True):
        self.held.hold(EVENTS)
        self.page.reload()
        navigate(self.page, f"schedule/week/2026-10-04?edit={self.w['id']}")
        expect(self.submit).to_be_enabled()
        reads_settled(self.page)
        wait_held(self.page, self.held[EVENTS])
        self.week = self.page.locator('.wk-grid').first.element_handle()
        # The page's own check every 10 s hears of nothing new either: on a slow machine it was there before the test.
        known = self.h.get('coordinator', '/api/pulse')
        self.page.route(PULSE, lambda route: route.fulfill(json=known))
        # Someone else's save makes the check on screen outdated. Its live update is told by the test.
        if saved:
            self.h.shift(self.w, start='2026-10-07T08:00:00+02:00', end='2026-10-07T12:00:00+02:00', people=[])
        self.news = live_change(self.page, self.h, self.w)

    def pulse(self, body):
        # The browser asks for the stream again at once: the next update waits for the test too.
        self.held[EVENTS].pop().fulfill(status=200, content_type='text/event-stream', body=body.replace('retry: 3600000', 'retry: 50'))

    def coming(self):
        """The live update of that save has the page read the rota again; the answer is held back, so nothing is drawn yet."""
        self.held.hold(self.reads)
        self.pulse(self.news)
        wait_held(self.page, self.held[self.reads])

    def saved_elsewhere(self):
        """That answer arrives while the button is down. The page's clock stands still from here (held_back moves it by
        10 ms at a time, step_clock): however slow the machine is, the press never lasts as long as its limit (HOLD_LIMIT)."""
        pause_clock(self.page)
        self.held.release(self.reads)

    def held_back(self):
        """The redraw waits for the press: the steps are closed, and the page on screen is the old one."""
        def closed():
            if self.submit.get_attribute('data-tip') != WHY:
                step_clock(self.page)
            return self.submit.get_attribute('data-tip') == WHY
        wait_until(self.page, closed, 'Submit was not closed for the redraw that waits')
        expect(self.submit).to_have_attribute('aria-disabled', 'true')
        assert self.week.evaluate('n => n.isConnected')

    def drawn(self):
        self.page.wait_for_function('n => !n.isConnected', arg=self.week)
        expect(self.page.locator(f'[data-tip="{WHY}"], body.page-behind')).to_have_count(0)


@contextmanager
def checked(browser, live_server, h, pointer='mouse', saved=True):
    w = h.lifecycle(h.shift(h.workspace('Held status'))['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900}, has_touch=pointer == 'touch')
    try:
        reads_settled(page)
        with holding(page) as held:
            draft = Checked(page, h, w, held)
            draft.open(saved)
            yield page, draft
    finally:
        context.close()


@pytest.mark.parametrize('pointer', INPUTS)
def test_an_outdated_check_never_looks_current_while_a_press_holds_its_redraw_back(browser, live_server, h, pointer):
    """Until the page is drawn again, Submit is closed and says why, and the footer says the page is being updated."""
    with checked(browser, live_server, h, pointer) as (page, draft):
        expect(draft.updating).to_be_hidden()
        draft.coming()
        press = Press(page, pointer, draft.duty)
        draft.saved_elsewhere()
        draft.held_back()
        page.clock.run_for(300)
        expect(page.locator('body.page-behind')).to_have_count(1)
        expect(draft.updating).to_contain_text('Updating…')
        draft.submit.dispatch_event('click')
        expect(draft.why).to_be_visible()
        assert page.locator('dialog[open]').count() == 0
        page.clock.resume()
        press.release()
        draft.drawn()
        expect(draft.updating).to_be_hidden()


# What the held button (Press marks it) opens. Heard on the document: a duty of a week whose rota is not read whole yet is
# taken by the week itself first, which reads the rota and presses again.
OPENS = """async () => {const {popover, showDialog} = await importBundle('dom.js');
    document.addEventListener('click', e => {const n = e.target.closest('[data-test-held]'); if (!n) return; e.stopImmediatePropagation(); %s;}, true);}"""


def test_a_status_stays_marked_while_what_the_press_opened_puts_the_redraw_off(browser, live_server, h):
    """The press opened a menu, so the redraw waits for that too: Submit stays closed until the page is really drawn."""
    with checked(browser, live_server, h, saved=False) as (page, draft):
        page.evaluate(OPENS % "popover(n, p => p.append('A menu'), {label: 'A menu'})")
        draft.coming()
        press = Press(page, 'mouse', draft.duty)
        draft.saved_elsewhere()
        draft.held_back()
        page.clock.resume()
        press.release()
        expect(page.locator('.popover')).to_be_visible()
        page.evaluate(FRAMES)
        draft.held_back()
        page.keyboard.press('Escape')
        draft.drawn()  # with nothing else happening: closing the menu is enough
        expect(draft.submit).to_be_enabled()


@pytest.mark.parametrize('then', ['the press ends', 'the press opens a menu'])
def test_a_colleagues_change_that_arrives_while_a_redraw_waits_is_read_and_drawn(browser, live_server, h, then):
    """What waits was read before the colleague's change. Nothing counts as seen by waiting: once the page is free it reads
    again and shows that change, with no further update to tell it, and not only at its own check every 10 s."""
    with checked(browser, live_server, h, saved=False) as (page, draft):
        page.evaluate(OPENS % ("popover(n, p => p.append('A menu'), {label: 'A menu'})" if then == 'the press opens a menu' else "window.pressed = true"))
        draft.coming()
        press = Press(page, 'mouse', draft.duty)
        draft.saved_elsewhere()
        draft.held_back()
        wait_held(page, draft.held[EVENTS])
        before = {s['id'] for s in h.detail(draft.w)['shifts']}
        h.shift(h.detail(draft.w)['workspace'], start='2026-10-08T08:00:00+02:00', end='2026-10-08T12:00:00+02:00', people=[])
        theirs = page.locator(f"#main [data-shift=\"{next(s['id'] for s in h.detail(draft.w)['shifts'] if s['id'] not in before)}\"]").first
        draft.pulse(live_change(page, h, draft.w))
        wait_held(page, draft.held[EVENTS])  # the update is in: its stream has ended, and the page asks for the next one
        for _ in range(40):  # it gathers updates for 0.3 s, then hears this one, and the press still holds the old page
            page.clock.run_for(10)
        draft.held_back()
        assert theirs.count() == 0
        press.release()
        page.clock.run_for(400)
        if then == 'the press opens a menu':
            expect(page.locator('.popover')).to_be_visible()
            draft.held_back()
            page.keyboard.press('Escape')
        freed = page.evaluate('Date.now()')
        wait_until(page, lambda: theirs.count() or step_clock(page), "the colleague's change was never drawn")
        assert page.evaluate('Date.now()') - freed < 8000, 'only the check every 10 s found it'
        wait_until(page, lambda: page.locator('body.page-behind').count() == 0 or step_clock(page), 'the page stayed marked as out of date')


OPENED = {'a dialog': "showDialog('Something else', '', body => body.append('Text'))",
          'a field': "const i = document.createElement('input'); i.type = 'text'; i.id = 'typing'; document.body.append(i); i.focus()"}


@pytest.mark.parametrize('opened', OPENED)
def test_what_the_press_opened_puts_the_redraw_off_only_until_it_is_closed(browser, live_server, h, opened):
    """Submit is closed as long as the page is out of date, so the page is drawn as soon as nothing is open any more."""
    with checked(browser, live_server, h, saved=False) as (page, draft):
        page.evaluate(OPENS % OPENED[opened])
        draft.coming()
        press = Press(page, 'mouse', draft.duty)
        draft.saved_elsewhere()
        draft.held_back()
        page.clock.resume()
        press.release()
        expect(page.locator('dialog[open]' if opened == 'a dialog' else '#typing:focus')).to_have_count(1)
        page.clock.run_for(1000)
        assert draft.week.evaluate('n => n.isConnected')
        assert page.evaluate("document.querySelector('.rota-decisions [data-step]').getAttribute('aria-disabled')") == 'true'
        if opened == 'a dialog':
            page.get_by_role('button', name='Close dialog', exact=True).click()
        else:
            page.evaluate("document.querySelector('#typing').remove()")
        draft.drawn()
        expect(draft.submit).to_be_enabled()


@pytest.mark.parametrize('ends_first', ['the redraw', 'the save'])
def test_submit_opens_only_when_neither_a_redraw_nor_a_save_holds_it(browser, live_server, h, ends_first):
    """Two reasons at once: the redraw held back by a press, then a save that starts. Either may end first; the one left
    keeps Submit closed in its own words, and Submit is itself again after both."""
    def save_starts():  # as an edit of this rota that is on its way
        page.evaluate("async rota => {window.endSave = (await importBundle('api.js')).beginSaveHold('shift.update', [rota]);}", draft.w['id'])

    def save_ends():
        page.evaluate('() => window.endSave()')

    def redraw_over():  # its reason ends, and nothing is drawn yet: the button on screen is the one both held
        page.evaluate("""async () => {const {behind, setBehind} = await importBundle('dom.js'); for (const part of [...behind.keys()]) setBehind(part, false);}""")
    with checked(browser, live_server, h) as (page, draft):
        tip, button = draft.submit.get_attribute('data-tip'), draft.submit.element_handle()
        draft.coming()
        press = Press(page, 'mouse', draft.duty)
        draft.saved_elsewhere()
        draft.held_back()
        save_starts()
        waits = re.compile('^Waits for the rota check')
        expect(draft.submit).to_have_attribute('data-tip', waits)
        if ends_first == 'the redraw':
            redraw_over()
            expect(draft.submit).to_have_attribute('data-tip', waits)
        else:
            save_ends()
            expect(draft.submit).to_have_attribute('data-tip', WHY)
        expect(draft.submit).to_have_attribute('aria-disabled', 'true')
        draft.submit.dispatch_event('click')
        assert page.locator('dialog[open]').count() == 0
        if ends_first == 'the redraw':
            save_ends()
        else:
            redraw_over()
        assert button.evaluate("n => [n.isConnected, n.getAttribute('aria-disabled'), n.dataset.tip ?? null]") == [True, None, tip]
        page.clock.resume()
        press.release()


@pytest.mark.parametrize('first', ['the redraw was held already', 'the redraw came during the press'])
def test_a_press_on_submit_itself_says_why_when_another_finger_holds_the_redraw_back(browser, live_server, h, first):
    """Closing Submit never swallows its own press: it ends in words, and the next one, once the page is drawn, is Submit's own."""
    with checked(browser, live_server, h, 'touch') as (page, draft):
        draft.coming()
        finger = Press(page, 'touch', draft.duty)
        if first == 'the redraw was held already':
            draft.saved_elsewhere()
            draft.held_back()
            press = Press(page, 'mouse', draft.submit)
        else:
            press = Press(page, 'mouse', draft.submit)
            draft.saved_elsewhere()
            draft.held_back()
        press.release()
        expect(draft.why).to_be_visible()
        assert page.locator('dialog[open]').count() == 0
        page.clock.resume()
        finger.release()
        draft.drawn()


def test_enter_while_space_is_held_on_submit_opens_its_dialog_once(browser, live_server, h):
    """The top bar's buttons act for a press by themselves (keepPresses): the Space let go after Enter is no second press."""
    with checked(browser, live_server, h, saved=False) as (page, draft):
        press = Press(page, 'keyboard', draft.submit)
        page.keyboard.press('Enter')
        expect(page.locator('dialog[open]')).to_have_count(1)
        press.release()
        page.evaluate(FRAMES)
        expect(page.locator('dialog[open]')).to_have_count(1)
        expect(page.locator('#toast-tray .toast')).to_have_count(0)
        assert not page.evaluate(HOLDING.replace('HERE', 'true'))


@pytest.mark.parametrize('pointer', INPUTS)
@pytest.mark.parametrize('words,stage,role', [('Submit for review…', 'draft', 'coordinator'), ('Publish…', 'approved', 'coordinator'), ('Approve rota', 'submitted', 'approver')])
def test_a_press_on_a_rotas_next_step_that_began_before_the_redraw_ends_in_its_dialog(browser, live_server, h, words, stage, role, pointer):
    """The top bar is drawn again at once, under the press: letting go still opens the step's dialog, once."""
    w = h.shift(h.workspace('Pressed step'))['workspace']
    w = h.lifecycle(w, 'validate')['workspace'] if stage == 'draft' else h.lifecycle(w, 'submit')['workspace']
    if stage == 'approved':
        w = h.lifecycle(w, 'approve', 'approver')['workspace']
    context, page = sign_in(browser, live_server, role, viewport={'width': 1440, 'height': 900}, has_touch=pointer == 'touch')
    try:
        reads_settled(page)
        with holding(page) as held:
            held.hold(EVENTS)
            page.reload()
            navigate(page, f"schedule/week/2026-10-04?edit={w['id']}")
            step = page.get_by_role('button', name=words, exact=True)
            expect(step).to_be_enabled()
            reads_settled(page)
            wait_held(page, held[EVENTS])
            old = step.element_handle()
            press = Press(page, pointer, step)
            held[EVENTS].pop().fulfill(status=200, content_type='text/event-stream', body=live_change(page, h, w, role))
            page.wait_for_function('n => !n.isConnected', arg=old)
            press.release()
            expect(page.locator('dialog[open]')).to_have_count(1)
            expect(page.locator('#toast-tray .toast')).to_have_count(0)
    finally:
        context.close()


def test_a_hold_as_short_as_a_click_closes_submit_but_shows_nothing(browser, live_server, h):
    """Submit closes at once. "Updating…" and dimmed counts come only when the wait outlasts an ordinary click."""
    with checked(browser, live_server, h) as (page, draft):
        page.evaluate("""() => {window.seen = []; new MutationObserver(() => window.seen.push(document.body.classList.contains('page-behind')))
            .observe(document.body, {attributes: true, attributeFilter: ['class']});}""")
        closed = """async on => {const {setBehind} = await importBundle('dom.js'); setBehind(document.querySelector('#main'), on);
            return [...document.querySelectorAll('.rota-decisions [data-step]')].map(b => b.getAttribute('aria-disabled'));}"""
        # In one task of the page: the time in between is none at all.
        assert page.evaluate("""async () => {const {setBehind} = await importBundle('dom.js'), main = document.querySelector('#main'), b = document.querySelector('.rota-decisions [data-step]');
            const look = () => {const c = getComputedStyle(b); return [c.color, c.backgroundColor, c.borderColor].join();}, before = look();
            setBehind(main, true); const during = [b.getAttribute('aria-disabled'), look() === before]; setBehind(main, false); return [...during, b.getAttribute('aria-disabled')];}""") == ['true', True, None]
        page.clock.run_for(1000)
        assert True not in page.evaluate('window.seen')
        expect(draft.updating).to_be_hidden()
        assert page.evaluate(closed, True) == ['true']
        page.clock.run_for(300)
        expect(page.locator('body.page-behind')).to_have_count(1)
        expect(draft.updating).to_contain_text('Updating…')
        assert page.evaluate(closed, False) == [None]
        expect(page.locator('body.page-behind')).to_have_count(0)


def grant(h, role):
    h.command('admin', 'role.grant', {'identity_id': h.seed['identities']['coordinator'], 'role': role, 'starts_on': '2020-01-01', 'reason': 'Synthetic second role'})


def withdraw(page, h, w, role='coordinator'):
    """The coordinator loses `role` and keeps the other one they have; the live update that says so, for the test to tell."""
    binding = next(b for b in h.get('admin', '/api/access')['bindings'] if b['identity_id'] == h.seed['identities']['coordinator'] and b['role'] == role)
    h.command('admin', 'role.revoke', {'reason': 'Synthetic end of a role'}, binding['id'], binding['revision'])
    return live_change(page, h, w)


HOLDING = """async () => {const {pressing, behind} = await importBundle('dom.js'); return pressing(document.body) || HERE && behind.size > 0;}"""


@pytest.mark.parametrize('pointer', INPUTS)
@pytest.mark.parametrize('change', ['the access was withdrawn', 'one of two roles was withdrawn', 'the session was ended', 'another account or department'])
def test_a_change_of_access_waits_for_no_press(browser, live_server, h, change, pointer):
    """A duty is held down for good and the page stands still for it. What the person may no longer see goes at once: no
    time passes on the page's clock, which stands still from saved_elsewhere on."""
    withdrawn = change.endswith('withdrawn')
    if withdrawn:
        grant(h, 'approver')
    with checked(browser, live_server, h, pointer) as (page, draft):
        if withdrawn:
            told = withdraw(page, h, draft.w, 'coordinator' if change == 'the access was withdrawn' else 'approver')
        draft.coming()
        Press(page, pointer, draft.duty)
        draft.saved_elsewhere()
        draft.held_back()
        if withdrawn:
            wait_held(page, draft.held[EVENTS])
        assert page.evaluate(HOLDING.replace('HERE', 'false'))  # no time limit can end the hold
        if withdrawn:
            draft.pulse(told)
        elif change == 'the session was ended':
            page.evaluate("dispatchEvent(new CustomEvent('session-expired', {detail: {code: 'ACCESS_REVOKED'}}))")
        else:  # every change of the account or its department goes through this one reset
            page.evaluate("async () => (await importBundle('api.js')).clearSessionState()")
        # The same person with one role less: the page stays marked as out of date until it is drawn for the other.
        holding_on = HOLDING.replace('HERE', 'false' if change == 'one of two roles was withdrawn' else 'true')
        wait_until(page, lambda: not page.evaluate(holding_on), 'the press still holds the page')
        if withdrawn:  # what the lost role showed is gone, or cannot be used until it is drawn again
            assert draft.week.evaluate("n => !n.isConnected || !!n.closest('[inert]')")
        page.clock.resume()
        if change == 'one of two roles was withdrawn':
            draft.drawn()
            expect(draft.submit).to_be_enabled()
        elif change != 'another account or department':
            expect(draft.submit).to_have_count(0)
            assert not draft.week.evaluate('n => n.isConnected')


@pytest.mark.parametrize('pointer', INPUTS)
@pytest.mark.parametrize('listed', [True, False], ids=['still listed', 'no longer listed'])
def test_a_rota_the_server_refuses_goes_at_once_whatever_is_held_down(browser, live_server, h, pointer, listed):
    """The rota on screen is read again during a press and is no longer this person's to read: no press keeps it there."""
    with checked(browser, live_server, h, pointer) as (page, draft):
        if not listed:
            unlisted(draft)
        draft.coming()
        press = Press(page, pointer, draft.duty)
        pause_clock(page)  # no time limit can end the hold
        since = page.evaluate('Date.now()')
        page.route(rota_reads(draft), lambda route: route.fulfill(**refusal(403, 'FORBIDDEN')))
        for route in draft.held[draft.reads]:
            route.fulfill(**refusal(403, 'FORBIDDEN'))
        draft.held[draft.reads].clear()
        wait_until(page, lambda: not draft.week.evaluate('n => n.isConnected') or step_clock(page), 'the press keeps the refused rota on screen')
        assert page.evaluate('Date.now()') - since < 2000
        press.release()
        page.clock.resume()
        reads_settled(page)
        expect(draft.submit).to_have_count(0)
        expect(page.locator('.dock-panel, dialog[open], body.page-behind')).to_have_count(0)


@pytest.mark.parametrize('pointer', INPUTS)
def test_a_refused_rota_goes_with_the_window_over_it_whatever_is_held_down(browser, live_server, h, pointer):
    """The window opened after the server had refused the rota, while the rest of the page was still being read. A button in
    it is held down: the rota and the window go at once all the same."""
    with checked(browser, live_server, h, pointer) as (page, draft):
        unlisted(draft)
        draft.coming()
        draft.held.hold(DAYS)
        page.route(rota_reads(draft), lambda route: route.fulfill(**refusal(403, 'FORBIDDEN')))
        for route in draft.held[draft.reads]:
            route.fulfill(**refusal(403, 'FORBIDDEN'))
        draft.held[draft.reads].clear()
        wait_held(page, draft.held[DAYS])  # read after the rota
        page.evaluate("async () => (await importBundle('dom.js')).showDialog('Something else', '', body => body.append('Text'))")
        press = Press(page, pointer, page.get_by_role('button', name='Close dialog', exact=True))
        pause_clock(page)
        since = page.evaluate('Date.now()')
        draft.held.release(DAYS)
        wait_until(page, lambda: not draft.week.evaluate('n => n.isConnected') and not page.locator('dialog[open]').count() or step_clock(page),
                   'the refused rota stays under its window')
        assert page.evaluate('Date.now()') - since < 2000
        press.release()
        page.clock.resume()
        expect(draft.submit).to_have_count(0)
        expect(page.locator('dialog[open], body.page-behind')).to_have_count(0)


@contextmanager
def published_days(browser, live_server, h, pointer):
    """A published week on screen, and `ask()`: the page reads it again while its clock stands still but for that."""
    _, days, _ = my_duties(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900}, has_touch=pointer == 'touch',
                            route=f'schedule/week/{days[1]}?edit=none')
    try:
        settle(page)
        duty = page.locator('#schedule-view [data-person]:visible').first
        expect(duty).to_be_visible()

        def ask():
            pause_clock(page)
            reads_settled_in_press(page)  # a check of the page's own that was due just then: a connection back during it reads twice
            reconnect(page)
            reads_settled_in_press(page)
        yield page, duty, ask
    finally:
        context.close()


@pytest.mark.parametrize('pointer', INPUTS)
@pytest.mark.parametrize('where', ['the page', 'the open panel'])
def test_a_published_week_the_server_refuses_goes_at_once_whatever_is_held_down(browser, live_server, h, where, pointer):
    with published_days(browser, live_server, h, pointer) as (page, duty, ask):
        button = duty
        if where == 'the open panel':
            duty.click()
            button = page.locator('.dock-panel .dock-body').get_by_role('button').first
            expect(button).to_be_visible()
            settle(page)
        press = Press(page, pointer, button)
        page.route(DAYS, answers(403, 'FORBIDDEN'))
        ask()
        since, shown = page.evaluate('Date.now()'), page.locator('#schedule-view [data-session]')
        wait_until(page, lambda: not shown.count() and not page.locator('.dock-panel').count() or step_clock(page), 'the press keeps the refused week on screen')
        assert page.evaluate('Date.now()') - since < 2000
        press.release()
        page.clock.resume()
        settle(page)
        expect(page.locator('#schedule-view [data-session], .dock-panel, body.page-behind')).to_have_count(0)


@pytest.mark.parametrize('pointer', INPUTS)
@pytest.mark.parametrize('where', ['the page', 'the open panel'])
def test_a_refresh_that_fails_during_a_press_moves_nothing_and_the_next_one_draws_once(browser, live_server, h, where, pointer):
    """What is said about data that may be old goes in above the page and above an open panel. A button held down stays where
    it is, and its press counts; the footer says it meanwhile. The connection returns once: the week is read once and, after
    the press, drawn once, though the live stream reopens and says its first message while that read is on its way."""
    with published_days(browser, live_server, h, pointer) as (page, duty, ask):
        page.evaluate(WATCHED)
        page.evaluate('() => {frames_.deaf = true}')  # a reopened stream is heard when the test says so: it starts a read too
        banner, old = page.locator('#main > .stale-banner'), page.locator('.app-footer [data-may-be-old]')
        button = duty
        if where == 'the open panel':
            duty.click()
            button = page.locator('.dock-panel .dock-body').get_by_role('button').first
            expect(button).to_be_visible()
            settle(page)
        # Counted; in the panel it is a person's name, whose own page would open.
        button.evaluate("(n, stay) => n.addEventListener('click', e => {window.clicks = (window.clicks || 0) + 1; if (stay) e.stopImmediatePropagation();}, true)",
                        where == 'the open panel')
        press, before = Press(page, pointer, button), box(button)
        page.evaluate("""() => {window.stripShown = 0; const strip = document.querySelector('.global-status-strip');
            new MutationObserver(() => {if (!strip.hidden) window.stripShown++;}).observe(strip, {attributes: true, attributeFilter: ['hidden']});}""")
        page.route(DAYS, FAILURES['unavailable'])
        ask()
        wait_until(page, lambda: old.count() or step_clock(page), 'the failed refresh was not said')
        assert box(button) == before
        assert page.evaluate('window.stripShown') == 0  # nor did it move and come back: the next answer hides the strip again
        press.release()
        page.clock.resume()
        page.wait_for_function('() => window.clicks')
        expect(banner).to_have_count(1)
        settle(page)
        assert page.evaluate('window.clicks') == 1

        page.evaluate("""() => {window.draws = 0; const seen = new Set([document.querySelector('#main #schedule-view')]);
            new MutationObserver(() => {const n = document.querySelector('#main #schedule-view'); if (n && !seen.has(n)) {seen.add(n); window.draws++;}})
                .observe(document.querySelector('#main'), {childList: true, subtree: true});}""")
        pause_clock(page)
        reads_settled_in_press(page)
        page.unroute(DAYS)
        asked = []
        page.on('request', lambda r: asked.append(r) if DAYS.search(r.url) else None)
        with holding(page) as held:
            held.hold(DAYS)
            reconnect(page)
            # The drop closed the stream, one opened just before it too: only one opened from here on counts, and what it says.
            page.evaluate('() => {frames_.streams = frames_.updates.length = 0}')
            # The last read has only just failed: the next one comes five seconds after it at the earliest (read_again.ts).
            wait_until(page, lambda: held[DAYS] or page.clock.run_for(500), 'the page never read the week again')
            wait_held(page, held[DAYS])
            wait_until(page, lambda: page.evaluate('() => frames_.streams') or page.clock.run_for(500), 'the page never opened its stream again')
            wait_until(page, lambda: page.evaluate('() => frames_.updates.length'), 'the stream said nothing')
            press = Press(page, pointer, duty)
            page.evaluate('() => frames_.hear()')
            held.release(DAYS)
            reads_settled_in_press(page)
            assert page.evaluate('window.draws') == 0
            press.release()
            page.clock.resume()
            expect(banner).to_have_count(0)
            settle(page)
            settle(page)
        assert (len(asked), page.evaluate('window.draws')) == (1, 1)


@pytest.mark.parametrize('pointer', INPUTS)
def test_the_status_strip_above_the_page_comes_and_goes_only_after_the_press(browser, live_server, h, pointer):
    with published_days(browser, live_server, h, pointer) as (page, duty, _):
        duty.evaluate("n => n.addEventListener('click', e => {window.clicks = (window.clicks || 0) + 1; e.stopImmediatePropagation();}, true)")
        pause_clock(page)
        reads_settled_in_press(page)
        for count, (name, detail, shown) in enumerate([('api-status', '{status: 503}', 1), ('api-status-clear', '{}', 0)], 1):
            press, before = Press(page, pointer, duty), box(duty)
            page.evaluate(f"() => {{dispatchEvent(new CustomEvent('{name}', {{detail: {detail}}}))}}")
            page.clock.run_for(40)
            assert box(duty) == before
            press.release()
            page.clock.run_for(40)
            expect(page.locator('.global-status-strip:visible')).to_have_count(shown)
            assert page.evaluate('window.clicks') == count


@pytest.mark.parametrize('pointer', INPUTS)
@pytest.mark.parametrize('let_go', ['in time', 'after the limit'])
def test_a_page_read_again_after_an_own_save_is_locked_only_once_a_press_on_it_has_ended(browser, live_server, h, pointer, let_go):
    """After the person's own save the page stays, locked, while it is read again (#4439). A button pressed on it just before
    counts first. One held past the limit reaches nothing, and is told so."""
    self_approval(h, 'coordinator', 'approver')
    context, page = sign_in(browser, live_server, 'admin', viewport={'width': 1440, 'height': 900}, route='access/routes', has_touch=pointer == 'touch')
    try:
        with holding(page) as held:
            _, form = end_permission(page, h, 'Fictional both')
            held.hold(ACCOUNT)
            save_dialog(form, 'End permission')
            wait_held(page, held[ACCOUNT])  # the page is still usable
            button = page.locator('#main').get_by_role('button', name=re.compile('^Filter')).first
            button.evaluate("n => {window.clicks = 0; n.addEventListener('click', () => {window.clicks++;}, true);}")
            press = Press(page, pointer, button)
            pause_clock(page)
            held.hold(LISTED)
            held.release(ACCOUNT)
            if let_go == 'in time':
                wait_until(page, lambda: page.evaluate("async () => (await importBundle('dom.js')).behind.size") or step_clock(page), 'the page never waited for the press')
                assert not button.evaluate("n => !!n.closest('[inert]')") and not held[LISTED]
                press.release()
                page.clock.resume()
                wait_held(page, held[LISTED])
                assert page.evaluate('window.clicks') == 1
            else:
                wait_until(page, lambda: held[LISTED] or page.clock.run_for(500), 'the page waited for good')
                assert button.evaluate("n => !!n.closest('[inert]')")
                press.release()
                page.clock.resume()
                expect(page.locator('#toast-tray .toast').filter(has_text='The page changed while you pressed, so nothing was done.')).to_have_count(1)
                assert page.evaluate('window.clicks') == 0
            held.release(LISTED)
            expect(page.locator('#main [inert], body.page-behind')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('answer', ['refused', 'nothing applied'])
def test_the_news_that_a_change_was_refused_waits_for_no_press(browser, cp_server, h, answer):
    """Apply is on its way when another button is held down. Its refusal is said at once, though the redraw waits."""
    with finished(browser, cp_server, h, 'mouse') as (page, panel, w), holding(page) as held:
        apply = panel.get_by_role('button', name='Apply 1 change', exact=True)
        expect(apply).to_be_enabled(timeout=15000)
        reads_settled(page)
        held.hold('**/api/commands')
        apply.click()
        wait_held(page, held['**/api/commands'])
        press = Press(page, 'mouse', page.locator(DUTY).first)
        pause_clock(page)  # the press never lasts as long as its limit, however slow the machine is
        said = page.locator('#toast-tray .toast.error')
        expect(said).to_have_count(0)
        route = held['**/api/commands'].pop()
        if answer == 'refused':
            route.fulfill(status=409, json={'error': {'code': 'RUN_NOT_READY', 'message': 'This result cannot be applied.'}})
        else:
            route.fulfill(json={'reconciliation': {'status': 'content_conflict'}})
        wait_until(page, lambda: said.count() or page.clock.run_for(10), 'the refusal was not said')
        assert page.evaluate("async () => (await importBundle('dom.js')).pressing(document.body)"), 'the button must still be held down'
        press.release()


@pytest.mark.parametrize('pointer', INPUTS)
def test_a_press_that_is_down_when_a_live_update_starts_its_redraw_counts(browser, live_server, h, pointer):
    """A page that is not the Schedule takes its parts out and back when a redraw starts: that waits for the press as well."""
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900}, has_touch=pointer == 'touch')
    try:
        reads_settled(page)
        with holding(page) as held:
            held.hold(EVENTS)
            page.reload()
            navigate(page, 'people')
            row = page.locator('#main tr.dt-open button, #main tr.dt-open a[href]').first
            expect(row).to_be_visible()
            reads_settled(page)
            wait_held(page, held[EVENTS])
            row.evaluate("n => {window.clicks = 0; n.addEventListener('click', e => {window.clicks++; e.stopImmediatePropagation(); e.preventDefault();}, true);}")
            node = row.element_handle()
            pulse = h.get('coordinator', '/api/pulse')
            pulse.update(activity=pulse['activity'] + 1, changes=[{'scope': 'people', 'id': None}])
            press = Press(page, pointer, row)
            with page.expect_response('**/api/catalogues*'):  # the update has begun to read
                held[EVENTS].pop().fulfill(status=200, content_type='text/event-stream', body=one_pulse(pulse))
            page.evaluate(FRAMES)
            press.release()
            page.wait_for_function('() => window.clicks')
            page.wait_for_function('n => !n.isConnected', arg=node)
            assert page.evaluate('window.clicks') == 1
    finally:
        context.close()


def under_the_messages(page, control):
    """Scrolled so that `control` lies where the next message appears, just above the footer."""
    control.evaluate("""n => {const r = n.getBoundingClientRect(), foot = document.querySelector('.app-footer').getBoundingClientRect().top;
        scrollBy({top: r.top + r.height / 2 - (foot - 40), behavior: 'instant'});}""")
    page.evaluate(FRAMES)


@pytest.mark.parametrize('pointer', ['mouse', 'touch', 'keyboard'])
def test_a_newer_inbox_message_takes_the_place_of_a_pressed_one_only_after_the_press(browser, live_server, h, pointer):
    """On a phone the newest inbox message replaces the one before it: not from under a finger that holds its button."""
    inbox = """async title => {const {notify} = await importBundle('dom.js');
        notify(title, 'info', {label: 'Open inbox', run: () => {(window.opened ||= []).push(title);}}, undefined, undefined, {group: 'inbox'});}"""
    context, page = on_phone(browser, live_server, h, 390, 568, has_touch=pointer == 'touch')
    try:
        navigate(page, 'home')
        reads_settled(page)
        page.evaluate(inbox, 'First')
        page.evaluate(FRAMES)
        first = page.locator('#toast-tray .toast').filter(has_text='First').get_by_role('button', name='Open inbox', exact=True)
        first.evaluate("n => Promise.allSettled(n.closest('.toast').getAnimations().map(a => a.finished))")  # it slides into its place
        before, press = box(first), Press(page, pointer, first)
        page.evaluate(inbox, 'Second')
        page.evaluate(FRAMES)
        assert box(first) == before
        press.release()
        page.wait_for_function('() => window.opened')
        page.clock.run_for(400)
        assert page.evaluate('window.opened') == ['First']
        expect(page.locator('#toast-tray .toast')).to_have_count(1)
        expect(page.locator('#toast-tray .toast')).to_contain_text('Second · 1 more')
    finally:
        context.close()


@pytest.mark.parametrize('pointer', ['mouse', 'touch', 'keyboard'])
def test_a_message_that_lands_on_a_held_button_leaves_it_its_press(browser, live_server, h, pointer):
    context, page = on_phone(browser, live_server, h, 390, 568, has_touch=pointer == 'touch')
    try:
        navigate(page, 'home')
        home_drawn(page)  # a card draws after its answer, and could still do so between the measure and the press
        acknowledge = page.get_by_role('button', name='I acknowledge: A required notice', exact=True)
        under_the_messages(page, acknowledge)
        acknowledge.evaluate("n => {window.clicks = 0; n.addEventListener('click', e => {window.clicks++; e.stopImmediatePropagation();}, true);}")
        before = box(acknowledge)
        press = Press(page, pointer, acknowledge)
        page.evaluate(SAY, ['Swap rota change in review'])
        page.evaluate(FRAMES)
        assert box(acknowledge) == before
        tray = page.locator('#toast-tray').bounding_box()
        assert tray['y'] < before[1] + before[3] / 2 < tray['y'] + tray['height'], 'the message must lie over the button'
        press.release()
        page.wait_for_function('() => window.clicks')
        page.clock.run_for(400)
        assert page.evaluate('window.clicks') == 1
        # The message is itself again: its own button takes the next press.
        page.locator('#toast-tray .toast').get_by_role('button', name='Dismiss message').click()
        expect(page.locator('#toast-tray .toast')).to_have_count(0)
        assert page.evaluate('window.clicks') == 1
    finally:
        context.close()


CALENDAR, HOME, SESSIONS = '**/api/calendar?*', '**/api/home', '**/api/schedule/sessions?*'


@contextmanager
def late_home(browser, live_server, h, pointer, *late):
    """A phone's Home whose `late` answers are held; below their cards a button, whose clicks are counted and do nothing."""
    context, page = on_phone(browser, live_server, h, 390, 568, has_touch=pointer == 'touch')
    try:
        home_drawn(page)
        with holding(page) as held:
            for read in late:
                held.hold(read)
            page.reload()
            for read in late:
                wait_held(page, held[read])
            button = page.get_by_role('button', name='I acknowledge: A required notice', exact=True)
            expect(button).to_be_visible()
            reads_settled(page, [route for read in late for route in held[read]])
            page.clock.run_for(600)  # past the least a waiting state shows
            button.evaluate("n => {window.clicks = 0; n.addEventListener('click', e => {window.clicks++; e.stopImmediatePropagation(); window.clicked?.();}, true);}")
            expect(page.locator(WAITS)).to_have_count(len(late))
            yield page, held, button
    finally:
        context.close()


WAITS, DRAWN = '#main .home-card .loading', 'No other duties found.'


def answer(held, read, **refused):
    """The held answers of `read` reach the page: as the server gives them, or refused."""
    for route in held[read]:
        if refused:
            route.fulfill(**refused)
        else:
            route.fulfill(response=route_fetch(route))
    held[read].clear()
    held.release(read)  # what the page asks next


@pytest.mark.parametrize('pointer', ['mouse', 'touch', 'keyboard'])
@pytest.mark.parametrize('late', ['Coming up', 'Needs you', 'the offline line'])
def test_a_home_card_that_arrives_late_never_moves_a_held_button(browser, live_server, h, pointer, late):
    """Home's cards draw one by one, each when its answer is in, and move what is below them."""
    reads = {'Coming up': [CALENDAR], 'Needs you': [HOME], 'the offline line': [CALENDAR, HOME]}[late]
    with late_home(browser, live_server, h, pointer, *reads) as (page, held, button):
        press = Press(page, pointer, button)
        before = box(button)
        pause_clock(page)
        for read in reads:
            answer(held, read, **(refusal(503, 'DATABASE_UNAVAILABLE') if late == 'the offline line' else {}))
        reads_settled_in_press(page)
        page.clock.run_for(100)
        assert box(button) == before
        press.release()
        page.clock.resume()
        page.wait_for_function('() => window.clicks')
        expect(page.locator(WAITS)).to_have_count(0)
        expect(page.locator('#main .home-offline')).to_have_count(1 if late == 'the offline line' else 0)
        assert page.evaluate('window.clicks') == 1


@pytest.mark.parametrize('answered', ['read', 'failed'])
def test_who_you_are_with_never_moves_a_held_button(browser, live_server, h, answered):
    """The next duty's own line is read after its card is drawn, and takes more or less room than its waiting state."""
    context, page = on_phone(browser, live_server, h, 390, 568)
    try:
        home_drawn(page)
        with holding(page) as held:
            held.hold(SESSIONS)
            page.reload()
            wait_held(page, held[SESSIONS])
            waiting = page.locator('#main .home-hero-with .loading')
            expect(waiting).to_have_count(1)
            button = page.get_by_role('button', name='I acknowledge: A required notice', exact=True)
            expect(button).to_be_visible()
            reads_settled(page, held[SESSIONS])
            page.clock.run_for(600)
            page.evaluate(FRAMES)
            button.evaluate("n => {window.clicks = 0; n.addEventListener('click', e => {window.clicks++; e.stopImmediatePropagation();}, true);}")
            press, before = Press(page, 'mouse', button), box(button)
            pause_clock(page)
            answer(held, SESSIONS, **(refusal(503, 'DATABASE_UNAVAILABLE') if answered == 'failed' else {}))
            reads_settled_in_press(page)
            page.clock.run_for(100)
            assert box(button) == before
            press.release()
            page.clock.resume()
            page.wait_for_function('() => window.clicks')
            expect(waiting).to_have_count(0)
            expect(page.locator('#main .home-hero-with .read-failed')).to_have_count(1 if answered == 'failed' else 0)
    finally:
        context.close()


HOME_ENDS = {**{end: PAGE_ENDS[end] for end in ('the finger slid off', 'the window was left')},
             'the press opened another page': ('mouse', lambda page, press: press.release())}


@pytest.mark.parametrize('end', HOME_ENDS)
def test_a_home_card_held_back_draws_the_newest_answer_however_the_press_ends(browser, live_server, h, end):
    """The answer it waits with is older than the one a refresh brings during the same press."""
    pointer, let_go = HOME_ENDS[end]
    with late_home(browser, live_server, h, pointer, CALENDAR) as (page, held, button):
        if end == 'the press opened another page':
            page.evaluate("() => {window.clicked = () => {location.hash = '#inbox';};}")
        press = Press(page, pointer, button)
        pause_clock(page)
        answer(held, CALENDAR)
        reads_settled_in_press(page)
        expect(page.locator(WAITS)).to_have_count(1)
        w = h.workspace('Later rota', on_day(14), on_day(21))  # published by somebody else meanwhile
        h.publish(h.shift(w, f'{on_day(15)}T08:00:00+02:00', f'{on_day(15)}T12:00:00+02:00', people=[h.seed['people'][0]])['workspace'])
        reconnect(page)
        reads_settled_in_press(page)
        let_go(page, press)
        page.clock.resume()
        if end == 'the press opened another page':
            expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'inbox')
            navigate(page, 'home')
        expect(page.locator('#main .home-duty-list > li')).to_have_count(1)  # the later duty, after the next one
        home_drawn(page)
        expect(page.locator('body.page-behind')).to_have_count(0)


@pytest.mark.parametrize('what', ['five seconds passed', 'the card was refused', 'the session was ended'])
def test_a_held_button_holds_a_home_card_five_seconds_at_most_and_a_refusal_never(browser, live_server, h, what):
    """The button is never let go. Of what waits for it nothing waits longer than the limit; a refused card, and a page that is
    no longer theirs, wait at no time: the page's clock hardly moves."""
    with late_home(browser, live_server, h, 'keyboard', CALENDAR) as (page, held, button):
        Press(page, 'keyboard', button)
        pause_clock(page)
        since, waits = page.evaluate('Date.now()'), page.locator(WAITS)
        answer(held, CALENDAR, **(refusal(403, 'FORBIDDEN') if what == 'the card was refused' else {}))
        reads_settled_in_press(page)
        if what == 'five seconds passed':
            expect(waits).to_have_count(1)
            page.clock.run_for(5000)
        elif what == 'the session was ended':
            page.evaluate("dispatchEvent(new CustomEvent('session-expired', {detail: {code: 'ACCESS_REVOKED'}}))")
        wait_until(page, lambda: not waits.count() or step_clock(page), 'the press still holds the card')
        if what == 'five seconds passed':
            expect(page.locator('#main .home-duties')).to_contain_text(DRAWN)
        else:
            assert page.evaluate('Date.now()') - since < 2000
            expect(page.get_by_text(DRAWN)).to_have_count(0)


@pytest.mark.parametrize('pointer', INPUTS)
def test_an_answer_that_waits_for_a_held_button_never_comes_back_over_a_refusal(browser, live_server, h, pointer):
    """"Needs you" reads itself again at a moment its answer names (a delegation that starts or ends). A good answer waits for
    the button; the next one is refused and drawn at once. Letting go brings nothing of the older one back."""
    context, page = on_phone(browser, live_server, h, 390, 568, has_touch=pointer == 'touch')
    try:
        needs, reads, second = page.locator('#main .home-needs'), [], []

        def home(route):
            reads.append(route)
            if len(reads) == 2:
                second.append(route)  # answered once the button is held, however long the page took to draw
            elif len(reads) == 3:
                route.fulfill(**refusal(403, 'FORBIDDEN'))
            else:
                good(route)

        def good(route):
            reply = route_fetch(route)
            route.fulfill(response=reply, json={**reply.json(), 'review_refresh_in_ms': 1000})
        page.route(HOME, home)
        page.reload()
        home_drawn(page, second)
        expect(needs).to_contain_text('A required notice')
        button = page.get_by_role('button', name='I acknowledge: A required notice', exact=True)
        button.evaluate("n => {window.clicks = 0; n.addEventListener('click', e => {window.clicks++; e.stopImmediatePropagation();}, true);}")
        press = Press(page, pointer, button)
        pause_clock(page)
        for count in (2, 3):  # the good one, then the refused one, while the button is held
            wait_until(page, lambda: len(reads) >= count or page.clock.run_for(100), 'the card never read itself again')
            if count == 2:
                good(second.pop())
            reads_settled_in_press(page)
        refused = needs.get_by_text('Not available for your role.')
        wait_until(page, lambda: refused.count() or step_clock(page), 'the refusal waits for the press')
        expect(needs).not_to_contain_text('A required notice')
        press.release()
        page.clock.resume()
        page.wait_for_function('() => window.clicks')
        page.clock.run_for(500)  # the press has ended for the page as well, and what waited for it has run
        page.evaluate(FRAMES)
        expect(refused).to_be_visible()
        expect(needs).not_to_contain_text('A required notice')
    finally:
        context.close()


# The rules themselves, on a small part of a real page: `part` holds the buttons One and Two and an input in its label;
# `draw()` puts new ones in their place, the focus moving along, as a redraw of the app does.
BENCH = """async () => {const dom = await importBundle('dom.js'), host = document.createElement('div');
    host.id = 'part'; host.style.setProperty('position', 'fixed'); host.style.setProperty('inset', '120px auto auto 300px'); host.style.setProperty('z-index', '9');
    document.querySelector('#main').append(host);
    window.bench = {dom, host, draws: 0, hits: [], draw() {const had = host.contains(document.activeElement) ? document.activeElement.textContent : null; bench.draws++;
        host.replaceChildren(...['One', 'Two'].map(name => {const b = document.createElement('button'), n = bench.draws; b.type = 'button'; b.textContent = name;
            b.style.setProperty('width', '120px'); b.style.setProperty('height', '60px'); b.addEventListener('click', e => {bench.hits.push(name + n); bench.clicked?.(e);}); return b;}),
            Object.assign(document.createElement('label'), {innerHTML: 'Words <input type=text>'}));
        if (had) [...host.querySelectorAll('button')].find(b => b.textContent === had)?.focus();}};
    bench.draw();}"""


@contextmanager
def bench(browser, live_server, pointer='mouse'):
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900}, has_touch=True)
    try:
        navigate(page, 'home')
        reads_settled(page)
        page.evaluate(BENCH)
        pause_clock(page)  # the limits below are the page's own time, moved by the test
        yield page, page.locator('#part').get_by_role('button', name='One', exact=True), page.locator('#part').get_by_role('button', name='Two', exact=True)
    finally:
        context.close()


@pytest.mark.parametrize('pointer', INPUTS)
def test_a_press_kept_past_its_limit_never_presses_what_took_its_place(browser, live_server, h, pointer):
    """The part is drawn again under a press that lasts too long, with another button in the same place and in focus."""
    with bench(browser, live_server) as (page, one, two):
        press = Press(page, pointer, one)
        page.evaluate('bench.dom.redrawAfterPress(bench.host, bench.draw)')
        page.clock.run_for(4900)
        assert page.evaluate('bench.draws') == 1
        page.clock.run_for(100)
        assert page.evaluate('bench.draws') == 2
        press.release()
        page.clock.run_for(400)
        expect(page.locator('#toast-tray .toast').filter(has_text='The page changed while you pressed, so nothing was done.')).to_have_count(1)
        assert page.evaluate('bench.hits') == []
        one.click()  # the next press is an ordinary one
        assert page.evaluate('bench.hits') == ['One2']


@pytest.mark.parametrize('pointer', INPUTS)
@pytest.mark.parametrize('then', ['the next button moves up', 'another button takes its place'])
def test_a_press_whose_button_is_gone_says_that_nothing_was_done(browser, live_server, h, pointer, then):
    """Something that asks nobody removes the button under the press, long before the limit. The browser sends no click for
    it, by touch least of all: the person reads one sentence, and nothing else is pressed."""
    with bench(browser, live_server) as (page, one, two):
        press = Press(page, pointer, one)
        page.evaluate("document.querySelector('[data-test-held]').remove()" if then == 'the next button moves up' else 'bench.draw()')
        page.evaluate(TICK)
        press.release()
        page.clock.run_for(400)
        expect(page.locator('#toast-tray .toast').filter(has_text='The page changed while you pressed, so nothing was done.')).to_have_count(1)
        assert page.evaluate('bench.hits') == []


@pytest.mark.parametrize('waits', ['a redraw', 'a read that starts again'])
def test_several_presses_in_a_row_never_hold_one_redraw_longer_than_the_limit(browser, live_server, h, waits):
    with bench(browser, live_server) as (page, one, two):
        first = Press(page, 'touch', one)
        page.evaluate({'a redraw': 'bench.dom.redrawAfterPress(bench.host, bench.draw)', 'a read that starts again': """() => {const {pressing, pressEnds, setBehind} = bench.dom;
            const load = async () => {if (pressing(bench.host)) {await pressEnds(bench.host); return load();} bench.draw(); setBehind(bench.host, false);}; void load();}"""}[waits])
        page.clock.run_for(3000)
        second = Press(page, 'mouse', two)
        first.release()
        page.clock.run_for(1900)
        page.evaluate(TICK)
        assert page.evaluate('[bench.draws, bench.dom.behind.size]') == [1, 1]
        page.clock.run_for(200)
        page.evaluate(TICK)
        assert page.evaluate('[bench.draws, bench.dom.behind.size]') == [2, 0]
        second.release()


TICK = 'Promise.resolve().then(() => {})'


def test_only_the_newest_redraw_of_a_part_is_drawn_and_every_other_wait_still_ends(browser, live_server, h):
    with bench(browser, live_server) as (page, one, two):
        press = Press(page, 'mouse', one)
        page.evaluate("""() => {window.done = []; const {redrawAfterPress, whenPressEnds, pressEnds} = bench.dom;
            redrawAfterPress(bench.host, () => done.push('older')); void pressEnds(bench.host).then(() => done.push('read'));
            whenPressEnds(bench.host, () => done.push('message')); redrawAfterPress(bench.host, () => done.push('newest'));}""")
        press.release()
        page.clock.run_for(1)
        page.evaluate(TICK)
        assert sorted(page.evaluate('done')) == ['message', 'newest', 'read']
        assert page.evaluate('bench.hits') == ['One1']


def test_a_press_settled_for_one_pointer_never_costs_another_its_click(browser, live_server, h):
    """The mouse is let go on a button drawn again at once (as the top bar's); a finger already down elsewhere still presses."""
    with bench(browser, live_server) as (page, one, two):
        page.evaluate("""() => {window.kept = 0; const bar = document.createElement('div'); bar.id = 'bar'; bench.bar = bar; bench.host.before(bar);
            for (const k of ['position:fixed', 'left:300px', 'top:40px', 'z-index:9']) bar.style.setProperty(...k.split(':'));
            bench.drawBar = () => {const b = document.createElement('button'); b.type = 'button'; b.textContent = 'Kept'; b.addEventListener('click', () => {window.kept++;});
                bar.replaceChildren(b); bench.dom.keepPresses(bar, () => 'same');}; bench.drawBar();}""")
        finger = Press(page, 'touch', two)
        mouse = Press(page, 'mouse', page.locator('#bar button'))
        page.evaluate('bench.drawBar()')
        mouse.release()
        page.clock.run_for(1)
        assert page.evaluate('window.kept') == 1
        finger.release()
        page.wait_for_function('() => bench.hits.length')
        assert page.evaluate('[window.kept, bench.hits]') == [1, ['Two1']]


def test_a_space_typed_into_a_labelled_field_is_no_press(browser, live_server, h):
    with bench(browser, live_server) as (page, one, two):
        page.locator('#part input').focus()
        page.keyboard.down('Space')
        assert page.evaluate('bench.dom.pressing(document.body)') is False
        page.keyboard.up('Space')
        assert page.locator('#part input').input_value() == ' '


@pytest.mark.parametrize('pointer', ['mouse', 'touch'])
def test_a_hold_ends_with_the_click_even_when_the_button_stops_it(browser, live_server, h, pointer):
    """A confirm (armed) stops its click: the page must not wait for the longer time a touch without a click gets."""
    with bench(browser, live_server) as (page, one, two):
        page.evaluate('() => {bench.clicked = e => e.stopImmediatePropagation();}')
        press = Press(page, pointer, one)
        page.evaluate('bench.dom.redrawAfterPress(bench.host, bench.draw)')
        press.release()
        page.wait_for_function('() => bench.hits.length')
        page.clock.run_for(1)
        assert page.evaluate('[bench.draws, bench.hits]') == [2, ['One1']]


def test_nothing_of_an_earlier_person_waits_or_stays_marked_after_the_session_ends(browser, live_server, h):
    """At once, in the same task: no part of the page is remembered. What waited goes on only when the new state stands."""
    with bench(browser, live_server) as (page, one, two):
        Press(page, 'mouse', one)
        assert page.evaluate("""async () => {const {pressEnds, setBehind, behind, pressing} = bench.dom, api = await importBundle('api.js'), out = [];
            setBehind(document.querySelector('#main'), true);  // put off by a dialog: no press waits for it
            const key = api.sessionKey(); void pressEnds(bench.host).then(() => out.push(api.sessionKey() !== key));
            out.push(behind.size); api.clearSessionState(); out.push(behind.size, pressing(document.body));
            await new Promise(done => queueMicrotask(() => queueMicrotask(() => queueMicrotask(done)))); return [...out, behind.size];}""") == [2, 0, False, True, 0]
        expect(page.locator('body.page-behind')).to_have_count(0)


def test_a_top_bar_button_held_down_does_nothing_once_the_access_is_withdrawn(browser, live_server, h):
    """Nothing else is being read: the live update that withdraws the access ends that press as well."""
    grant(h, 'approver')
    with checked(browser, live_server, h) as (page, draft):
        withdrawn = withdraw(page, h, draft.w)
        press = Press(page, 'mouse', draft.submit)
        draft.pulse(withdrawn)
        expect(draft.submit).to_have_count(0)
        press.release()
        page.evaluate(FRAMES)
        assert page.locator('dialog[open]').count() == 0
        expect(page.locator('#toast-tray .toast').filter(has_text='nothing was done')).to_have_count(0)


def test_the_news_that_a_run_did_not_start_waits_for_no_press_and_stays(browser, cp_server, h):
    w = _seed_sunday_and_monday(h, 'Refused start')
    context, page = sign_in(browser, cp_server, 'coordinator', viewport={'width': 1440, 'height': 900}, route=f"planner/{w['id']}")
    try:
        open_scheduling(page)
        panel = page.locator('#auto-panel')
        with holding(page) as held:
            reads_settled(page)
            held.hold('**/api/commands')
            panel.get_by_role('button', name='Run auto-schedule', exact=True).click()
            wait_until(page, lambda: any(r.request.post_data_json['kind'] == 'job.create' for r in held['**/api/commands']), 'no run was asked for')
            press = Press(page, 'mouse', panel.get_by_role('button').first)
            pause_clock(page)
            for route in held['**/api/commands']:
                route.fulfill(status=409, json={'error': {'code': 'RUN_REFUSED', 'message': 'Not now.'}})
            held['**/api/commands'].clear()
            said = panel.get_by_text("The run didn't start. Not now.")
            wait_until(page, lambda: page.clock.run_for(10) or said.count(), 'the refusal was not said')
            assert page.evaluate("async () => (await importBundle('dom.js')).pressing(document.querySelector('#auto-panel'))"), 'the button must still be held down'
            press.page.mouse.move(5, 5)
            press.release()
            page.clock.resume()
            reads_settled(page)
            expect(said).to_have_count(1)
    finally:
        context.close()


def test_the_line_about_a_newer_version_never_moves_a_button_held_down(amending, h):
    """It goes in above what the panel holds. A button held down there stays where it is, and its press counts."""
    page = amending
    week(page, h)
    duty(page, h, 0).click()
    panel = page.locator('.dock-panel')
    panel.get_by_role('button', name='Add a person', exact=True).click()  # a step under way: the panel is not drawn again
    panel.get_by_role('searchbox').fill('Staff')
    page.evaluate("""() => document.querySelector('.dock-panel .dock-body').prepend(Object.assign(document.createElement('button'),
        {id: 'held', type: 'button', textContent: 'Held', onclick: () => {window.counted = (window.counted || 0) + 1;}}))""")
    reads_settled(page)
    press = Press(page, 'mouse', page.locator('#held'))
    pause_clock(page)
    top = "() => document.querySelector('#held').getBoundingClientRect().top"
    before = page.evaluate(top)
    with page.expect_response(lambda r: '/api/publications' in r.url):
        page.publish()
    reads_settled_in_press(page)
    assert panel.locator('[data-outdated]').count() == 0 and page.evaluate(top) == before
    press.release()
    page.clock.resume()
    expect(panel.locator('[data-outdated]')).to_contain_text(NEWER)
    assert page.evaluate('window.counted') == 1


SAVES = re.compile(r'/api/commands$')


@pytest.mark.parametrize('pointer', ['mouse', 'keyboard'])
def test_a_held_save_counts_once_when_a_colleague_saves_another_session_of_the_rota(desk, rota, pointer):
    """The session form reads the rota's new version again while its Save is held down (#4470). Save stays where it is, and
    letting go saves once: both changes are in the rota."""
    page, form = desk.page, edit_first(desk, rota)
    form.get_by_label('Participation role', exact=True).first.select_option('supervisor')
    expect(form).to_contain_text('Not saved yet')
    save, sent = form.get_by_role('button', name='Save draft session', exact=True), []
    page.on('response', lambda r: sent.append(r.status) if SAVES.search(r.url) and r.request.post_data_json['kind'] == 'shift.update' else None)
    press, before = Press(page, pointer, save), box(save)
    pause_clock(page)
    now = edit_second(desk, rota, participants=[])
    heard = "now => document.querySelector('.dock-panel form') && !document.querySelector('.dock-panel form').textContent.includes('Not saved yet')"
    wait_until(page, lambda: page.evaluate(heard, now) or step_clock(page), 'the form never heard of the colleague')
    reads_settled_in_press(page)
    assert box(save) == before
    press.release()
    page.clock.resume()
    expect(form).to_have_count(0, timeout=30000)
    assert sent == [200]
    shifts = {s['id']: s for s in desk.h.detail(rota)['shifts']}
    assert [p['participation'] for p in shifts[rota['first']]['participants']] == ['supervisor']
    assert shifts[rota['second']]['participants'] == []


@pytest.mark.parametrize('pointer', ['mouse', 'keyboard'])
@pytest.mark.parametrize('typed', [True, False], ids=['it asks', 'it opens again'])
def test_what_a_colleague_changed_in_the_same_session_waits_for_a_held_button(desk, rota, typed, pointer):
    """The box "Yours / Now" goes in above the form, and with nothing typed the form is opened again. Neither pushes away or
    takes a button that is held down: it comes once that is let go, and the press counts."""
    page, form = desk.page, edit_first(desk, rota)
    if typed:
        form.get_by_label('Participation role', exact=True).first.select_option('supervisor')
        expect(form).to_contain_text('Not saved yet')
    button = form.get_by_role('button', name=re.compile('^Remove')).first
    button.evaluate("n => {window.clicks = 0; n.addEventListener('click', e => {window.clicks++; e.stopImmediatePropagation();}, true);}")
    press, before, node = Press(page, pointer, button), box(button), button.element_handle()
    pause_clock(page)
    edit_second(desk, rota, shift=rota['first'], participants=[])
    asks = page.get_by_role('group', name='This session changed. Nothing of yours is saved yet.', exact=True)
    wait_until(page, lambda: asks.count() or not node.evaluate('n => n.isConnected') or form.get_by_role('button', name='Calculate draft impact', exact=True).is_disabled()
               or step_clock(page), 'the form never heard of the colleague')
    reads_settled_in_press(page)
    assert node.evaluate('n => n.isConnected') and asks.count() == 0
    assert box(button) == before
    press.release()
    page.clock.resume()
    page.wait_for_function('() => window.clicks')
    if typed:
        expect(asks).to_be_visible()
    else:
        expect(page.locator('.toast').filter(has_text='This session changed meanwhile.')).to_be_visible()
    page.wait_for_function('n => !n.isConnected', arg=node) if not typed else None
    assert page.evaluate('window.clicks') == 1


@pytest.mark.parametrize('pointer', ['mouse', 'touch', 'keyboard'])
def test_a_held_menu_entry_counts_when_a_refresh_redraws_the_page_during_the_press(browser, live_server, h, pointer):
    """Issue #5098: holding a press on an entry of an open kept menu (Schedule → Rota tools → Print or export…)
    while an in-flight refresh arrives and redraws the opener defers rebuilding the menu items until release so the
    action runs on the first release with zero lost-press notice."""
    w = h.shift(h.workspace('Held menu entry'), people=h.seed['people'][:1])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900}, has_touch=pointer == 'touch', route=f"planner/{w['id']}")
    try:
        reads_settled(page)
        ws_read = re.compile(rf'/api/workspaces/{re.escape(w["id"])}(\?|$)')
        with holding(page) as held:
            held.hold(EVENTS)
            page.reload()
            tools = page.locator('.planner-bar').get_by_role('button', name='Rota tools', exact=True)
            expect(tools).to_be_visible()
            reads_settled(page)
            wait_held(page, held[EVENTS])
            old_tools = tools.element_handle()
            # Start a refresh before opening the menu and hold its workspace read until the menu entry is held down.
            held.hold(ws_read)
            h.shift(w, start='2026-10-07T08:00:00+02:00', end='2026-10-07T12:00:00+02:00', people=[])
            held[EVENTS].pop().fulfill(status=200, content_type='text/event-stream', body=live_change(page, h, w))
            wait_held(page, held[ws_read])
            tools.click()
            menu = page.get_by_role('menu', name='Rota tools', exact=True)
            item = menu.get_by_role('menuitem', name='Print or export…', exact=True)
            expect(item).to_be_visible()
            held_item = item.element_handle()
            press = Press(page, pointer, item)
            pause_clock(page)
            held.release(ws_read)
            wait_until(page, lambda: not old_tools.evaluate('n => n.isConnected') or step_clock(page), 'the top bar never redrew')
            reads_settled_in_press(page)
            # The kept menu re-anchored to the replacement opener without ripping out the held entry.
            assert held_item.evaluate('n => n.isConnected')
            expect(menu).to_be_visible()
            press.release()
            page.clock.resume()
            expect(page.get_by_role('dialog', name='Print or export', exact=True)).to_be_visible(timeout=15000)
            expect(page.locator('#toast-tray .toast').filter(has_text='The page changed while you pressed, so nothing was done.')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('pointer', ['mouse', 'touch'])
def test_a_held_press_on_an_empty_table_row_survives_shared_datatable_refresh(browser, live_server, h, pointer):
    """Issue #5587: holding a press on an empty part of a .dt-open row on People while an async table.refresh()
    arrives (with no per-screen whenPressEnds wrapper) defers the table redraw until release so the row opens on the
    first release with zero lost-press notice."""
    context, page = sign_in(browser, live_server, 'admin', viewport={'width': 1440, 'height': 900}, has_touch=pointer == 'touch', route='people')
    try:
        expect(page.locator('[data-table="people"] tbody tr.dt-open[data-row]').first).to_be_visible()
        reads_settled(page)
        # Trigger People's background /api/access load (which calls table.refresh() directly) and hold it in flight,
        # then return to the Active table so rows are visible when the answer lands.
        access_url = re.compile(r'.*/api/access$')
        with holding(page) as held:
            held.hold(access_url)
            saved_btn = page.locator('[data-table="people"] .dt-saved')
            saved_btn.click()
            page.get_by_role('menuitemradio', name='Needs account invite', exact=True).click()
            wait_held(page, held[access_url])
            saved_btn.click()
            page.get_by_role('menuitemradio', name='Active staff by rank', exact=True).click()
            rows = page.locator('[data-table="people"] tbody tr.dt-open[data-row]')
            expect(rows.first).to_be_visible()
            first_row = rows.first
            first_name = first_row.locator('td[data-col="name"] strong').inner_text()
            # Press an empty part of a non-interactive cell in the row (not a button, link, or checkbox).
            cell = first_row.locator('td[data-col]:not(.dt-edit)').last
            held_row = first_row.element_handle()
            tbody = page.locator('[data-table="people"] tbody')
            tbody.evaluate("n => n.dataset.drawn = 'before'")
            press = Press(page, pointer, cell)
            pause_clock(page)
            with page.expect_response(access_url) as reply:
                held.release(access_url)
            reply.value.finished()
            reads_settled_in_press(page)
            assert held_row.evaluate('n => n.isConnected')
            expect(tbody).to_have_attribute('data-drawn', 'before')
            press.release()
            page.clock.resume()
            expect(page.locator('.dock-panel')).to_contain_text(first_name)
            expect(page.locator('[data-table="people"] tbody')).not_to_have_attribute('data-drawn', 'before')
            expect(page.locator('#toast-tray .toast').filter(has_text='The page changed while you pressed, so nothing was done.')).to_have_count(0)
    finally:
        context.close()
