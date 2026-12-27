"""Messages (toasts): placed above the bars of whatever they sit in, out of any side panel's way, each dismissible,
Ctrl/⌘ Z runs the newest Undo (frontend audit X-16, X-17, G-22; owner decision OD-8) and Alt M reaches it (issue 1408)."""
import json
import re

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, expect

from .test_browser import browser, live_server, sign_in, config_section, open_config, open_rota, open_scheduling, save_dialog, save_settings, navigate, holding, wait_until  # noqa: F401
from .test_browser_access_page import staff_identity
from .test_browser_autoschedule_fix_outcome import CLASH_CAUSE, SUMMARY, _inject, _workspace
from .test_browser_autoschedule_review import DESKTOP, _open, _run
from .test_browser_held_press import Press
from .test_browser_person_profile import open_person, person
from .test_browser_tags import tag_row

pytestmark = pytest.mark.browser
MESSAGE = 'Session settings saved.'


def save_sessions(page, minutes):
    page.get_by_label('Sign out after inactivity', exact=True).fill(str(minutes))
    save_settings(page, 'A fictional session limit')
    return page.locator('#toast-tray .toast').filter(has_text=MESSAGE)


# Where the newest message stood, frame by frame, each change once: why one stood too high for a moment is not known yet.
PLACES = """() => { const seen = window.__places = []; let last = ''; const t0 = performance.now(); const look = () => {
  const tray = document.querySelector('#toast-tray'), toast = tray?.querySelector('.toast:not([hidden])'), at = n => n && Math.round(n.getBoundingClientRect().bottom);
  const now = {message: at(toast), tray: tray && {in: tray.parentElement.localName, style: tray.getAttribute('style')},
    dialogs: [...document.querySelectorAll('dialog')].map(d => [d.open, d.querySelector('h2')?.textContent, at(d)]),
    footer: [...document.querySelectorAll('.app-footer')].map(f => [Math.round(f.getBoundingClientRect().top), f.offsetHeight]),
    held: !!document.querySelector(':active')};
  const said = JSON.stringify(now); if (said !== last && toast) { last = said; seen.push([Math.round(performance.now() - t0), now]); }
  if (seen.length < 200) requestAnimationFrame(look); }; look(); }"""


@pytest.mark.parametrize('viewport', [{'width': 1440, 'height': 1000}, {'width': 390, 'height': 844}])
def test_a_message_after_a_dialog_sits_just_above_the_page_footer_and_ctrl_z_undoes_it(browser, live_server, h, viewport):
    before = h.get('admin', '/api/access')['sessions']['idle_minutes']
    context, page = sign_in(browser, live_server, 'admin', viewport)
    try:
        open_config(page, 'Sign-in sessions')
        page.evaluate(PLACES)
        toast = save_sessions(page, 35)
        expect(toast).to_be_visible()
        # X-16: handed back from the closed dialog, the tray is restacked for the page: just above the status footer,
        # not floating where the dialog's footer was.
        def above_the_footer():
            box, footer = toast.bounding_box(), page.locator('.app-footer').bounding_box()
            return 0 <= footer['y'] - (box['y'] + box['height']) <= 80
        wait_until(page, above_the_footer, lambda: json.dumps(page.evaluate('window.__places')), 5)
        expect(page.get_by_role('region', name='Messages')).to_contain_text(MESSAGE)
        assert h.get('admin', '/api/access')['sessions']['idle_minutes'] == 35
        # X-17 / OD-8: Ctrl Z outside a field runs the newest Undo.
        page.locator('#main').focus()
        page.keyboard.press('Control+z')
        expect(page.get_by_text('Undone. The previous values are back.', exact=True)).to_be_visible()
        assert h.get('admin', '/api/access')['sessions']['idle_minutes'] == before
        # Every message can be dismissed.
        done = page.locator('#toast-tray .toast').filter(has_text='Undone.')
        done.get_by_role('button', name='Dismiss message', exact=True).click()
        expect(done).to_have_count(0)
    finally:
        context.close()


def test_ctrl_z_in_a_text_field_stays_the_fields_own_undo(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_config(page, 'Sign-in sessions')
        toast = save_sessions(page, 40)
        expect(toast.get_by_role('button', name='Undo', exact=True)).to_be_visible()
        name = page.get_by_label('Longest session', exact=True)
        name.focus()
        page.keyboard.press('Control+z')
        expect(toast.get_by_role('button', name='Undo', exact=True)).to_be_visible()
        assert h.get('admin', '/api/access')['sessions']['idle_minutes'] == 40
    finally:
        context.close()


def test_messages_stay_clear_of_a_docked_panel(browser, live_server, h):
    """G-22: an Undo message still showing when a side panel docks moves over the page column, off the panel."""
    context, page = sign_in(browser, live_server, 'admin', {'width': 1440, 'height': 1000})
    try:
        open_config(page, 'Sign-in sessions')
        toast = save_sessions(page, 45)
        expect(toast).to_be_visible()
        panel = open_person(page, person(h))
        expect(toast).to_be_visible()
        page.wait_for_function("""() => {const t = document.querySelector('#toast-tray .toast'), p = document.querySelector('.dock-panel');
            return t && p && t.getBoundingClientRect().right <= p.getBoundingClientRect().left;}""")
        assert toast.bounding_box()['x'] + toast.bounding_box()['width'] <= panel.bounding_box()['x']
    finally:
        context.close()


def test_messages_stay_clear_of_a_pages_own_side_panel(browser, live_server, h):
    """Issue 1762: a page's own side panel (Auto-schedule) opening while an Undo message shows moves the message over
    the page column too, so no button in the panel sits under a message."""
    w = h.shift(h.workspace('Messages beside a panel'), people=[])['workspace']
    context, page = sign_in(browser, live_server, 'admin', {'width': 1440, 'height': 1000})
    try:
        open_config(page, 'Sign-in sessions')
        toast = save_sessions(page, 55)
        toast.hover()  # its time left pauses while the pointer is over it (WCAG 2.2.1)
        open_rota(page, w['id'])
        open_scheduling(page)
        toast.hover()
        expect(toast).to_be_visible()
        page.wait_for_function("""() => {const t = document.querySelector('#toast-tray .toast'), p = document.querySelector('#auto-panel');
            return t && p && t.getBoundingClientRect().right <= p.getBoundingClientRect().left;}""")
        assert page.evaluate("""() => [...document.querySelectorAll('#auto-panel button')].filter(b => b.getClientRects().length)
            .every(b => {const r = b.getBoundingClientRect(); if (r.bottom <= 0 || r.top >= innerHeight) return true;
                return !document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)?.closest('#toast-tray');})""")
        # Widening the open side panel keeps the message left of it, never overlapping the panel's controls.
        grip = page.locator('#auto-panel .panel-grip')
        grip.focus()
        for _ in range(4):
            page.keyboard.press('Shift+ArrowLeft')
        page.wait_for_function("""() => {const t = document.querySelector('#toast-tray .toast'), p = document.querySelector('#auto-panel');
            return t && p && t.getBoundingClientRect().right <= p.getBoundingClientRect().left && t.getBoundingClientRect().left >= 0;}""")
        assert toast.bounding_box()['x'] + toast.bounding_box()['width'] <= page.locator('#auto-panel').bounding_box()['x']
    finally:
        context.close()


def test_messages_clear_phone_save_bar_so_save_is_clickable(browser, live_server, h):
    """At phone width a visible toast lifts above a sticky save bar so the primary Save button stays clickable."""
    context, page = sign_in(browser, live_server, 'admin', {'width': 390, 'height': 844})
    try:
        open_config(page, 'Sign-in sessions')
        toast = save_sessions(page, 38)
        expect(toast).to_be_visible()
        name = page.get_by_label('Longest session', exact=True)
        name.fill('20')
        bar = page.locator('.save-bar')
        save = bar.get_by_role('button', name='Save settings', exact=True)
        expect(save).to_be_enabled()
        page.wait_for_function("""() => {
            const t = document.querySelector('#toast-tray .toast'), b = document.querySelector('.save-bar');
            return t && b && t.getBoundingClientRect().bottom <= b.getBoundingClientRect().top;
        }""")
        assert save.evaluate("""b => {
            const r = b.getBoundingClientRect();
            const el = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
            return !!el && b.contains(el);
        }""")
        save.click()
        expect(page.get_by_role('dialog')).to_be_visible()
    finally:
        context.close()


def test_auto_panel_still_to_fix_and_apply_stay_clear_of_toasts_at_1440(browser, live_server, h):
    """At 1440 wide a toast shown while Auto-schedule displays Still to fix and Apply stays left of the panel."""
    w = _workspace(h, 'Toast beside Still to fix')
    context, page, panel = _open(browser, live_server, h, w, DESKTOP, 'light')
    try:
        _inject(page, lambda job: job['result'].update(
            fix_list_before={'summary': {**SUMMARY, 'must': 3, 'places_open': 7}},
            fix_list_after={'summary': {**SUMMARY, 'must': 1, 'places_open': 7}, 'causes': [CLASH_CAUSE]},
            open_places_before=7, open_places_after=7))
        _run(page, h, panel)
        still = panel.get_by_role('region', name='Still to fix')
        apply_btn = panel.locator('.auto-foot .button.primary')
        expect(still).to_be_visible()
        expect(apply_btn).to_be_visible()
        page.evaluate("() => window.dispatchEvent(new CustomEvent('undo-unclaimed', {detail: 'Auto-schedule found conflicting requirements'}))")
        toast = page.locator('#toast-tray .toast').filter(has_text='Auto-schedule found conflicting requirements')
        expect(toast).to_be_visible()
        page.wait_for_function("""() => {
            const t = document.querySelector('#toast-tray .toast'), p = document.querySelector('#auto-panel');
            return t && p && t.getBoundingClientRect().right <= p.getBoundingClientRect().left;
        }""")
        assert toast.bounding_box()['x'] + toast.bounding_box()['width'] <= panel.bounding_box()['x']
        for target in (still.locator('li').first, apply_btn):
            assert target.evaluate("""node => {
                const r = node.getBoundingClientRect();
                const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                return !!hit && !hit.closest('#toast-tray');
            }""")
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_alt_m_reaches_the_newest_undo_which_stays_while_focused_and_hands_focus_back(browser, live_server, h):
    """Issue 1408 (WCAG 2.2 SC 2.1.1, 2.2.1, 2.4.3): one key from anywhere reaches the newest message's Undo, Escape goes
    back, the message outlives its timeout while focus is in it, and Undo (a save: the message turns into a saving note)
    or Dismiss pressed by keyboard hands focus back to the control it came from, not to the top of the document."""
    before = h.get('admin', '/api/access')['sessions']['idle_minutes']
    context, page = sign_in(browser, live_server, 'admin', {'width': 1440, 'height': 1000})
    try:
        open_config(page, 'Sign-in sessions')
        toast = save_sessions(page, 50)
        undo = toast.get_by_role('button', name='Undo', exact=True)
        origin = config_section(page, 'AI & agents')
        origin.focus()
        page.keyboard.press('Alt+m')
        expect(undo).to_be_focused()
        page.keyboard.press('Escape')
        expect(origin).to_be_focused()
        page.keyboard.press('Alt+m')
        expect(undo).to_be_focused()
        # An Undo message closes after 10 s; with focus in it, it stays (the page's clock runs past that at once).
        page.clock.fast_forward(11_000)
        expect(undo).to_be_visible()
        expect(undo).to_be_focused()
        page.keyboard.press('Enter')
        expect(origin).to_be_focused()
        undone = page.locator('#toast-tray .toast').filter(has_text='Undone. The previous values are back.')
        expect(undone).to_be_visible()
        assert h.get('admin', '/api/access')['sessions']['idle_minutes'] == before
        # A message with no action is reached at its Dismiss; dismissed by keyboard, focus goes back too.
        page.keyboard.press('Alt+m')
        expect(undone.get_by_role('button', name='Dismiss message', exact=True)).to_be_focused()
        page.keyboard.press('Enter')
        expect(undone).to_have_count(0)
        expect(origin).to_be_focused()
    finally:
        context.close()


UNDONE = 'Undone. The previous values are back.'
# Two frames after a layout change the messages have been placed for it (dom.ts followLayout).
FRAMES = '() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))'


def middle(node):
    """The centre of a message's button, once its message has stopped moving."""
    node.evaluate("n => Promise.allSettled(n.closest('.toast').getAnimations().map(a => a.finished))")
    box = node.bounding_box()
    return box['x'] + box['width'] / 2, box['y'] + box['height'] / 2


@pytest.mark.parametrize('label', ['Undo', 'Dismiss message'])
@pytest.mark.parametrize('place', ['panel', 'dialog'])
def test_a_press_on_a_message_counts_when_what_was_saved_closes_before_its_release(browser, live_server, h, place, label):
    """The message shows as soon as the save is stored; the side panel or dialog it was saved in closes a moment later,
    once the page has read the change. Here that moment falls between the press and its release."""
    context, page = sign_in(browser, live_server, 'admin', {'width': 1440, 'height': 1000})
    commands, reads = [], re.compile(r'/api/(?!commands|pulse|events$)')
    try:
        if place == 'panel':
            tag = h.configure('tags', {'name': 'Night_team', 'labels': ['people'], 'description': 'Before'})['record']
            stored = lambda: next(t for t in h.get('admin', '/api/catalogues')['tags'] if t['id'] == tag['id'])['description']
            open_config(page, 'Tags')
            tag_row(page, tag['name']).get_by_role('button', name='Edit', exact=True).click()
            box, save, said = page.locator('.dock-panel'), 'Save tag', 'Tag saved.'
            box.get_by_label('Description', exact=True).fill('After')
        else:
            who = staff_identity(h)
            stored = lambda: sorted(b['role'] for b in h.get('admin', '/api/access')['bindings']
                                    if b['identity_id'] == who['id'] and not b['revoked'])
            navigate(page, 'access/people')
            page.get_by_role('button', name=f"More actions for {who['display_name']}", exact=True).first.click()
            page.get_by_role('menuitem', name='Give a role', exact=True).click()
            box, save = page.get_by_role('dialog', name='Give a role to ' + who['display_name']), 'Give role'
            said = f"Credentialer role given to {who['display_name']}."
            box.get_by_label('Role', exact=True).select_option('credentialer')
            box.get_by_label('Reason', exact=True).fill('Fictional credential cover')
        before = stored()
        with holding(page) as held:
            held.hold(reads)
            box.get_by_role('button', name=save, exact=True).click()
            toast = page.locator('#toast-tray .toast').filter(has_text=said)
            expect(toast).to_be_visible()
            wait_until(page, lambda: any(r.request.method == 'GET' for r in held[reads]), 'the page never read its change')
            assert stored() != before
            page.on('request', lambda r: r.method == 'POST' and r.url.endswith('/api/commands') and commands.append(r))
            x, y = middle(toast.get_by_role('button', name=label, exact=True))
            # Its own clicks: a message also goes by itself after a while, which is no answer to a press on Dismiss.
            toast.get_by_role('button', name=label, exact=True).evaluate(
                "n => {window.clicks = 0; n.addEventListener('click', () => {window.clicks++;});}")
            page.mouse.move(x, y)
            page.mouse.down()
            expect(box).to_be_visible()
            held.release(reads)
        expect(box).to_have_count(0)
        page.evaluate(FRAMES)
        still = toast.get_by_role('button', name=label, exact=True).evaluate(
            '(n, [x, y]) => n.contains(document.elementFromPoint(x, y))', [x, y])
        page.mouse.up()
        if label == 'Undo':
            expect(page.get_by_text(UNDONE, exact=True)).to_be_visible()
            assert stored() == before
        expect(toast).to_have_count(0)
        assert len(commands) == (1 if label == 'Undo' else 0)
        assert label == 'Undo' or stored() != before
        assert page.evaluate('window.clicks') == 1
        assert still or place == 'dialog', 'the message moved away under the pointer'  # a closing dialog has to hand it over
    finally:
        context.close()


# Shows a message with one button that counts its presses, and older messages beside it.
SAY = """async button => {const {notify} = await importBundle('dom.js'); window.pressed = [];
  const act = name => () => {window.pressed.push(name);};
  if (button === 'Open it') notify('Newest saved.', 'info', undefined, undefined, {label: button, run: act(button)});
  else if (button === 'Dismiss message') notify('Newest saved.', 'info');
  else notify('Newest saved.', 'info', {label: button, run: act(button)});}"""
# What can move a message: a panel docking beside the page, a dialog closing or opening, other messages coming and going.
MOVES = {
    'panel': """() => {const p = document.createElement('aside'); p.className = 'side-panel test-panel';
        for (const [k, v] of Object.entries({position: 'fixed', top: '60px', right: '0', bottom: '0', width: '420px'})) p.style.setProperty(k, v);
        document.body.append(p);}""",
    'dialog': """async () => {const {showDialog, notify} = await importBundle('dom.js');
        showDialog('Something else', '', body => body.append('Text')); notify('Another message.', 'info');}""",
    'messages': """async () => {const {notify} = await importBundle('dom.js');
        for (const n of [1, 2, 3]) notify(`Message ${n}.`, 'info', {label: 'Undo', run: () => window.pressed.push('wrong')});
        notify('Newest saved.', 'info'); notify('Newer still.', 'info', {label: 'Undo', run: () => window.pressed.push('wrong')}, undefined, undefined, {supersedesUndo: true});}""",
}


@pytest.mark.parametrize('pointer', ['mouse', 'touch', 'keyboard'])
@pytest.mark.parametrize('move', list(MOVES))
def test_every_message_button_acts_once_however_its_message_is_moved_meanwhile(browser, live_server, h, move, pointer):
    context, page = sign_in(browser, live_server, 'admin', {'width': 1440, 'height': 1000}, has_touch=pointer == 'touch')
    acted = {}
    try:
        open_config(page, 'Department details')
        for name in ('Undo', 'Redo', 'Retry', 'Open it', 'Dismiss message'):
            page.evaluate("() => document.querySelector('#toast-tray')?.replaceChildren()")
            page.evaluate(SAY, name)
            toast = page.locator('#toast-tray .toast').filter(has_text='Newest saved.')
            button = toast.get_by_role('button', name=name, exact=True)
            # Dismiss has no action of its own to count, and a message also goes by itself after a while: its click counts.
            button.evaluate("""(n, name) => {window.mine = n.closest('.toast');
                if (name === 'Dismiss message') n.addEventListener('click', () => {window.pressed.push(name);});}""", name)
            middle(button)
            press = Press(page, pointer, button)
            page.evaluate(MOVES[move])
            page.evaluate(FRAMES)
            press.release()
            try:
                page.wait_for_function('() => !window.mine.isConnected')
            except PlaywrightTimeoutError:
                acted[name] = 'the message stayed'
            else:
                page.evaluate(FRAMES)
                acted[name] = page.evaluate('window.pressed')
            page.evaluate("""async () => {const {closeDialogs} = await importBundle('dom.js'); closeDialogs();
                document.querySelector('.test-panel')?.remove();}""")
        assert acted == {name: [name] for name in acted}
    finally:
        context.close()


def test_a_press_that_slides_off_a_message_button_does_nothing_and_the_message_then_moves(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin', {'width': 1440, 'height': 1000})
    try:
        open_config(page, 'Department details')
        page.evaluate(SAY, 'Undo')
        toast = page.locator('#toast-tray .toast').filter(has_text='Newest saved.')
        x, y = middle(toast.get_by_role('button', name='Undo', exact=True))
        page.mouse.move(x, y)
        page.mouse.down()
        page.evaluate(MOVES['panel'])
        page.evaluate(FRAMES)
        assert middle(toast.get_by_role('button', name='Undo', exact=True)) == (x, y)
        page.mouse.move(x - 600, y - 300)
        page.mouse.up()
        page.wait_for_function("""() => document.querySelector('#toast-tray').getBoundingClientRect().right
            <= document.querySelector('.test-panel').getBoundingClientRect().left""")
        expect(toast).to_be_visible()
        assert page.evaluate('window.pressed') == []
    finally:
        context.close()
