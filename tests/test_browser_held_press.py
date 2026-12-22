"""A button pressed while its place is drawn again: the press that began on it still counts, once, with a mouse, a finger
or the keyboard. A hold always ends, and what stands still meanwhile never passes for the current state.
(Messages: test_browser_toasts.py; the top bar: test_browser_publish_press.py; the Auto-schedule panel:
test_browser_autoschedule_held_press.py.)"""
import re
from contextlib import contextmanager

import pytest
from playwright.sync_api import expect

from .test_browser import browser, holding, live_server, navigate, open_config, open_rota, open_scheduling, reads_settled, sign_in, wait_held, wait_until  # noqa: F401
from .test_browser_autoschedule_budget import needs_more_time_job, needs_more_time_run
from .test_browser_autoschedule_held_press import ENDS as PANEL_ENDS, FRAMES, INPUTS, Press, finished
from .test_browser_autoschedule_state import one_pulse
from .test_browser_autoschedule_review import _seed_sunday_and_monday
from .test_browser_cp_sat import cp_server  # noqa: F401
from .test_browser_message_room import SAY, box, on_phone
from .test_browser_panel_slot import open_session_panel
from .test_browser_publish_press import EVENTS, live_change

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
            h.shift(w, start='2026-10-07T08:00:00+02:00', end='2026-10-07T12:00:00+02:00', people=[])
            with page.expect_response(re.compile('/api/(workspaces|schedule)/')):  # the redraw's own reads
                held[EVENTS].pop().fulfill(status=200, content_type='text/event-stream', body=live_change(page, h, w))
            reads_settled(page)
            page.evaluate(FRAMES)
            press.release()
            expect(page.locator('.dock-panel').get_by_role('heading', name='Edit session and participants')).to_have_count(1)
    finally:
        context.close()


def read_again(page):
    """Back on the tab, the open panel reads its jobs and draws itself again."""
    with page.expect_response(lambda r: '/api/jobs?workspace_id=' in r.url):
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    reads_settled(page)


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
    context, page = sign_in(browser, cp_server, 'coordinator', viewport={'width': 1440, 'height': 1000}, has_touch=pointer == 'touch')
    try:
        open_rota(page, w['id'])
        open_scheduling(page)
        panel = page.locator('#auto-panel')
        button = panel.get_by_role('button', name=name, exact=True)
        expect(button).to_be_enabled(timeout=15000)
        reads_settled(page)
        sent = posted(page)
        press = Press(page, pointer, button)
        read_again(page)
        press.release()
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
    context, page = sign_in(browser, cp_server, 'coordinator', viewport={'width': 1440, 'height': 900}, has_touch=pointer == 'touch')
    try:
        open_rota(page, workspace['id'])
        open_scheduling(page)
        go = page.locator('#auto-panel [data-run-continue]')
        expect(go).to_be_visible()
        reads_settled(page)
        sent = posted(page)
        press = Press(page, pointer, go)
        second = needs_more_time_job(h, workspace)
        read_again(page)
        press.release()
        page.evaluate(FRAMES)
        dialog = page.get_by_role('dialog', name='Continue auto-schedule', exact=True)
        if dialog.count():  # the run pressed: the server says it was replaced
            dialog.get_by_label('Reason', exact=True).fill('The run I pressed')
            dialog.get_by_role('button', name='Continue', exact=True).click()
            wait_until(page, lambda: sent, 'Continue sent nothing')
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
    context, page = sign_in(browser, live_server, 'admin', has_touch=pointer == 'touch')
    try:
        open_config(page, 'Department settings')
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
    context, page = sign_in(browser, live_server, 'admin', has_touch=True)
    try:
        open_config(page, 'Department settings')
        page.evaluate("""async () => {const {notify} = await importBundle('dom.js'); window.ran = 0;
            notify('Newest saved.', 'info', {label: 'Undo', run: () => {window.ran++;}});}""")
        undo = page.locator('#toast-tray .toast').get_by_role('button', name='Undo', exact=True)
        undo.evaluate("n => Promise.all(n.closest('.toast').getAnimations().map(a => a.finished))")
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


COVERAGE = re.compile(r'/api/publications/[^/]+/coverage')
DUTY = '.wk-grid button.pchip'


@contextmanager
def late_cover(browser, live_server, h, pointer):
    """The published week with its cover still being read: `draw()` lets the answer in, which draws the week again."""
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
            page.clock.run_for(10_500)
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
        self.page, self.h, self.w, self.held = page, h, w, held
        self.submit = page.get_by_role('button', name=SUBMIT, exact=True)
        self.duty = page.locator(DUTY).first
        self.updating = page.locator('.app-footer .footer-updating')
        self.why = page.locator('#toast-tray .toast').filter(has_text=WHY)

    def open(self):
        self.held.hold(EVENTS)
        self.page.reload()
        navigate(self.page, f"schedule/week/2026-10-04?edit={self.w['id']}")
        expect(self.submit).to_be_enabled()
        reads_settled(self.page)
        wait_held(self.page, self.held[EVENTS])
        self.week = self.page.locator('.wk-grid').first.element_handle()
        # Someone else's save makes the check on screen outdated. Its live update is told by the test (saved_elsewhere), so
        # little time passes between a press and the redraw it holds back.
        self.h.shift(self.w, start='2026-10-07T08:00:00+02:00', end='2026-10-07T12:00:00+02:00', people=[])
        self.news = live_change(self.page, self.h, self.w)

    def pulse(self, body):
        # The browser asks for the stream again at once: the next update waits for the test too.
        self.held[EVENTS].pop().fulfill(status=200, content_type='text/event-stream', body=body.replace('retry: 3600000', 'retry: 50'))

    def saved_elsewhere(self):
        """The live update of that save asks for a redraw."""
        self.pulse(self.news)

    def held_back(self):
        """The redraw waits for the press: the steps are closed, and the page on screen is the old one."""
        expect(self.submit).to_have_attribute('data-tip', WHY)
        expect(self.submit).to_have_attribute('aria-disabled', 'true')
        assert self.week.evaluate('n => n.isConnected')

    def drawn(self):
        self.page.wait_for_function('n => !n.isConnected', arg=self.week)
        expect(self.page.locator(f'[data-tip="{WHY}"], body.page-behind')).to_have_count(0)


@contextmanager
def checked(browser, live_server, h, pointer='mouse'):
    w = h.lifecycle(h.shift(h.workspace('Held status'))['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900}, has_touch=pointer == 'touch')
    try:
        reads_settled(page)
        with holding(page) as held:
            draft = Checked(page, h, w, held)
            draft.open()
            yield page, draft
    finally:
        context.close()


@pytest.mark.parametrize('pointer', INPUTS)
def test_an_outdated_check_never_looks_current_while_a_press_holds_its_redraw_back(browser, live_server, h, pointer):
    """Until the page is drawn again, Submit is closed and says why, and the footer says the page is being updated."""
    with checked(browser, live_server, h, pointer) as (page, draft):
        expect(draft.updating).to_be_hidden()
        press = Press(page, pointer, draft.duty)
        draft.saved_elsewhere()
        draft.held_back()
        expect(draft.updating).to_contain_text('Updating…')
        draft.submit.dispatch_event('click')
        expect(draft.why).to_be_visible()
        assert page.locator('dialog[open]').count() == 0
        press.release()
        draft.drawn()
        expect(draft.updating).to_be_hidden()


def test_a_status_stays_marked_while_what_the_press_opened_puts_the_redraw_off(browser, live_server, h):
    """The press opened a menu, so the redraw waits for that too: Submit stays closed until the page is really drawn."""
    with checked(browser, live_server, h) as (page, draft):
        draft.duty.evaluate("""async n => {const {popover} = await importBundle('dom.js');
            n.addEventListener('click', e => {e.stopImmediatePropagation(); popover(n, p => p.append('A menu'), {label: 'A menu'});}, true);}""")
        press = Press(page, 'mouse', draft.duty)
        draft.saved_elsewhere()
        draft.held_back()
        press.release()
        expect(page.locator('.popover')).to_be_visible()
        page.evaluate(FRAMES)
        draft.held_back()
        page.keyboard.press('Escape')
        page.clock.run_for(10_500)  # the next live check pays the redraw owed
        draft.drawn()


@pytest.mark.parametrize('ends_first', ['the redraw', 'the save'])
def test_submit_opens_only_when_neither_a_redraw_nor_a_save_holds_it(browser, live_server, h, ends_first):
    """Two reasons at once: the redraw held back by a press, then a save that starts. Either may end first; the one left
    keeps Submit closed in its own words, and Submit is itself again after both."""
    def save(kind):
        page.evaluate("kind => window.dispatchEvent(new CustomEvent(kind, {detail: {kind: 'shift.update'}}))", kind)

    def redraw_over():  # its reason ends, and nothing is drawn yet: the button on screen is the one both held
        page.evaluate("""async () => {const {behind, setBehind} = await importBundle('dom.js'); for (const part of [...behind]) setBehind(part, false);}""")
    with checked(browser, live_server, h) as (page, draft):
        tip, button = draft.submit.get_attribute('data-tip'), draft.submit.element_handle()
        press = Press(page, 'mouse', draft.duty)
        draft.saved_elsewhere()
        draft.held_back()
        save('rota-saving')
        waits = re.compile('^Waits for the rota check')
        expect(draft.submit).to_have_attribute('data-tip', waits)
        if ends_first == 'the redraw':
            redraw_over()
            expect(draft.submit).to_have_attribute('data-tip', waits)
        else:
            save('rota-save-settled')
            expect(draft.submit).to_have_attribute('data-tip', WHY)
        expect(draft.submit).to_have_attribute('aria-disabled', 'true')
        draft.submit.dispatch_event('click')
        assert page.locator('dialog[open]').count() == 0
        if ends_first == 'the redraw':
            save('rota-save-settled')
        else:
            redraw_over()
        assert button.evaluate("n => [n.isConnected, n.getAttribute('aria-disabled'), n.dataset.tip ?? null]") == [True, None, tip]
        press.release()


@pytest.mark.parametrize('first', ['the redraw was held already', 'the redraw came during the press'])
def test_a_press_on_submit_itself_says_why_when_another_finger_holds_the_redraw_back(browser, live_server, h, first):
    """Closing Submit never swallows its own press: it ends in words, and the next one, once the page is drawn, is Submit's own."""
    with checked(browser, live_server, h, 'touch') as (page, draft):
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
        finger.release()
        draft.drawn()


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
            held[EVENTS].pop().fulfill(status=200, content_type='text/event-stream', body=live_change(page, h, w))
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
            setBehind(main, true); const during = b.getAttribute('aria-disabled'); setBehind(main, false); return [during, b.getAttribute('aria-disabled')];}""") == ['true', None]
        page.clock.run_for(1000)
        assert True not in page.evaluate('window.seen')
        expect(draft.updating).to_be_hidden()
        assert page.evaluate(closed, True) == ['true']
        page.clock.run_for(300)
        expect(page.locator('body.page-behind')).to_have_count(1)
        expect(draft.updating).to_contain_text('Updating…')
        assert page.evaluate(closed, False) == [None]
        expect(page.locator('body.page-behind')).to_have_count(0)


HOLDING = """async () => {const {pressing, behind} = await importBundle('dom.js'); return pressing(document.body) || behind.size > 0;}"""


@pytest.mark.parametrize('pointer', INPUTS)
@pytest.mark.parametrize('change', ['the access was withdrawn', 'the session was ended', 'another account or department'])
def test_a_change_of_access_waits_for_no_press(browser, live_server, h, change, pointer):
    """A duty is held down for good and the page stands still for it. What the person may no longer see goes at once."""
    with checked(browser, live_server, h, pointer) as (page, draft):
        if change == 'the access was withdrawn':
            coordinator = h.seed['identities']['coordinator']
            h.command('admin', 'role.grant', {'identity_id': coordinator, 'role': 'auditor', 'starts_on': '2020-01-01', 'reason': 'Reads only from now on'})
            binding = next(b for b in h.get('admin', '/api/access')['bindings'] if b['identity_id'] == coordinator and b['role'] == 'coordinator')
            h.command('admin', 'role.revoke', {'reason': 'No longer a coordinator'}, binding['id'], binding['revision'])
            withdrawn = live_change(page, h, draft.w)
        Press(page, pointer, draft.duty)
        draft.saved_elsewhere()
        draft.held_back()
        if change == 'the access was withdrawn':
            wait_held(page, draft.held[EVENTS])
        assert page.evaluate(HOLDING)
        page.clock.pause_at(page.evaluate('Date.now()') + 100)  # no time limit can end the hold from here on
        assert page.evaluate(HOLDING)
        if change == 'the access was withdrawn':
            draft.pulse(withdrawn)
        elif change == 'the session was ended':
            page.evaluate("dispatchEvent(new CustomEvent('session-expired', {detail: {code: 'ACCESS_REVOKED'}}))")
        else:  # every change of the account or its department goes through this one reset
            page.evaluate("async () => (await importBundle('api.js')).clearSessionState()")
        wait_until(page, lambda: not page.evaluate(HOLDING), 'the press still holds the page')
        page.clock.resume()
        if change != 'another account or department':
            expect(draft.submit).to_have_count(0)
            assert not draft.week.evaluate('n => n.isConnected')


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
        said = page.locator('#toast-tray .toast.error')
        expect(said).to_have_count(0)
        route = held['**/api/commands'].pop()
        if answer == 'refused':
            route.fulfill(status=409, json={'error': {'code': 'RUN_NOT_READY', 'message': 'This result cannot be applied.'}})
        else:
            route.fulfill(json={'reconciliation': {'status': 'content_conflict'}})
        expect(said).to_have_count(1)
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
def test_a_message_that_lands_on_a_held_button_leaves_it_its_press(browser, live_server, h, pointer):
    context, page = on_phone(browser, live_server, h, 390, 568, has_touch=pointer == 'touch')
    try:
        navigate(page, 'home')
        reads_settled(page)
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
