"""A button pressed while its place is drawn again: the press that began on it still counts, once, with a mouse, a finger
or the keyboard. (Messages: test_browser_toasts.py; the top bar: test_browser_publish_press.py.)"""
import re

import pytest
from playwright.sync_api import expect

from apps.worker.main import process_one
from .test_browser import browser, footer_working, holding, live_server, open_config, open_rota, open_scheduling, reads_settled, sign_in, wait_held, wait_until  # noqa: F401
from .test_browser_autoschedule_budget import needs_more_time_job, needs_more_time_run
from .test_browser_autoschedule_live import start_run
from .test_browser_autoschedule_review import _run, _seed_sunday_and_monday, _undo
from .test_browser_cp_sat import _apply, _finish, cp_server  # noqa: F401
from .test_browser_panel_slot import open_session_panel
from .test_browser_publish_press import EVENTS, live_change

pytestmark = pytest.mark.browser
FRAMES = '() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))'


class Press:
    """One press held down on `button` until `release`."""
    def __init__(self, page, pointer, button):
        self.page, self.pointer = page, pointer
        # In one step: the page may draw the button again at any moment.
        x, y = button.evaluate('''n => {n.scrollIntoView({block: 'nearest'}); const r = n.getBoundingClientRect();
            return [r.left + r.width / 2, r.top + r.height / 2];}''')
        if pointer == 'keyboard':
            button.focus()
            page.keyboard.down('Space')
        elif pointer == 'touch':
            self.cdp = page.context.new_cdp_session(page)
            self.cdp.send('Input.dispatchTouchEvent', {'type': 'touchStart', 'touchPoints': [{'x': x, 'y': y}]})
        else:
            page.mouse.move(x, y)
            page.mouse.down()

    def release(self):
        if self.pointer == 'keyboard':
            self.page.keyboard.up('Space')
        elif self.pointer == 'touch':
            self.cdp.send('Input.dispatchTouchEvent', {'type': 'touchEnd', 'touchPoints': []})
        else:
            self.page.mouse.up()


@pytest.mark.parametrize('pointer', ['mouse', 'touch', 'keyboard'])
def test_continue_pressed_while_a_finished_check_redraws_the_panel_opens_its_dialog(browser, cp_server, h, pointer):
    workspace, _ = needs_more_time_run(h, 'Continue held')
    context, page = sign_in(browser, cp_server, 'coordinator', viewport={'width': 1440, 'height': 900}, has_touch=pointer == 'touch')
    try:
        open_rota(page, workspace['id'])
        open_scheduling(page)
        panel = page.locator('#auto-panel')
        go = panel.locator('[data-run-continue]')
        expect(go).to_be_visible()
        sessions = re.compile(r'/api/schedule/sessions')
        with holding(page) as held:
            panel.get_by_role('button', name='Check the whole rota', exact=True).click()
            footer_working(page, 'Waiting to check')
            held.hold(sessions)
            assert process_one(h.app.state.engine)
            wait_held(page, held[sessions])  # the redraw has begun and waits for its sessions
            press = Press(page, pointer, go)
            with page.expect_response(sessions):
                held.release(sessions)
            reads_settled(page)  # the redraw has read everything: it has replaced the panel, or waits for the release
            page.evaluate(FRAMES)
            press.release()
        expect(page.get_by_role('dialog', name='Continue auto-schedule', exact=True)).to_have_count(1)
        # What waited for the release is drawn: the check's own row says it ended.
        expect(panel.locator('.run-list li').filter(has_text='Full rota check').filter(has_text='Checked')).not_to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('pointer', ['mouse', 'touch', 'keyboard'])
@pytest.mark.parametrize('name,dialog', [('Stop and keep best', 'Stop and keep best'), ('Add 5 min', 'Add search time')])
def test_a_running_searchs_buttons_count_when_its_progress_is_drawn_during_the_press(browser, cp_server, h, name, dialog, pointer):
    context, page, stream, w, _ = start_run(browser, cp_server, h, [(4, 8, [])], has_touch=pointer == 'touch')
    try:
        stream.progress = {'stage': 'improving', 'elapsed_seconds': 8, 'search_started_seconds': 4}
        open_scheduling(page)
        panel = page.locator('#auto-panel')
        button = panel.get_by_role('button', name=name, exact=True)
        expect(button).to_be_enabled()
        press = Press(page, pointer, button)
        stream.wait_reads(page)  # each read of the run draws its progress and its buttons again
        page.evaluate(FRAMES)
        press.release()
        expect(page.get_by_role('dialog', name=dialog, exact=True)).to_have_count(1)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
        for job in h.get('coordinator', '/api/jobs?workspace_id=' + w['id'])['jobs']:
            if job['status'] in ('queued', 'running'):
                h.command('coordinator', 'job.cancel', {'reason': 'Browser test clean-up'}, job['id'], job['revision'])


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
@pytest.mark.parametrize('name,kind', [('Run auto-schedule', 'generation'), ('Check the whole rota', 'validation'),
                                       ('Apply 1 change', 'generation.apply'), ('Undo', 'workspace.undo')])
def test_an_auto_schedule_button_sends_its_command_once_when_the_panel_reads_again_during_the_press(browser, cp_server, h, name, kind, pointer):
    w = _seed_sunday_and_monday(h, 'Held panel')
    context, page = sign_in(browser, cp_server, 'coordinator', viewport={'width': 1440, 'height': 1000}, has_touch=pointer == 'touch')
    try:
        open_rota(page, w['id'])
        open_scheduling(page)
        panel = page.locator('#auto-panel')
        if name in ('Apply 1 change', 'Undo'):
            _run(page, h, panel)
            _finish(page, h)
        if name == 'Undo':
            _apply(page, h, panel, 'Apply 1 change')
        button = _undo(panel) if name == 'Undo' else panel.get_by_role('button', name=name, exact=True)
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
def test_review_opens_its_run_when_the_panel_reads_again_during_the_press(browser, cp_server, h, pointer):
    w = _seed_sunday_and_monday(h, 'Held review')
    context, page = sign_in(browser, cp_server, 'coordinator', viewport={'width': 1440, 'height': 1000}, has_touch=pointer == 'touch')
    try:
        open_rota(page, w['id'])
        open_scheduling(page)
        panel = page.locator('#auto-panel')
        _run(page, h, panel)
        _finish(page, h)
        review = panel.get_by_role('button', name='Review latest result', exact=True)
        expect(review).to_be_visible(timeout=15000)
        reads_settled(page)
        press = Press(page, pointer, review)
        read_again(page)
        press.release()
        expect(page.get_by_role('dialog', name=re.compile('^Auto-schedule results'))).to_have_count(1)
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
