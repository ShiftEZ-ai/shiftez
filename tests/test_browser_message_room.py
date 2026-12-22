"""On a phone a message never keeps a control out of reach (issue 4121): what it lies over gets room at its end, and nothing
under a finger moves or loses its press when a message arrives or leaves."""
import pytest
from playwright.sync_api import expect

from .test_announcement_receipts import notice
from .test_browser import browser, live_server, navigate, reads_settled, sign_in  # noqa: F401
from .test_browser_held_press import FRAMES, Press
from .test_browser_inbox import notify_all
from .test_browser_requests import new_request, published

pytestmark = pytest.mark.browser
# Every page a phone opens (app.ts paths, `phone`), for an employee and for who runs the rota.
PAGES = {'staff': ['home', 'inbox', 'requests', 'schedule/month', 'schedule/week', 'people', 'insights', 'feedback'],
         'coordinator': ['home', 'inbox', 'requests', 'schedule/issues', 'people', 'access']}
SCREENS = [pytest.param(390, 844, '', id='390'), pytest.param(320, 568, '', id='320'),
           pytest.param(390, 844, '200%', id='large-text'), pytest.param(390, 420, '', id='keyboard-open')]
SAY = """async words => {const {notify} = await importBundle('dom.js');
    for (const w of words) notify(w, 'info', {label: 'Undo', run: () => {}});}"""
# Every enabled control of `root`, drawn and not clipped away, that a message lies over; and the last one's box and name.
CONTROLS = """root => {
    const tray = document.querySelector('#toast-tray'), over = [...tray.querySelectorAll('.toast:not([hidden])')].map(t => t.getBoundingClientRect());
    const all = [...root.querySelectorAll('button,a[href],input,select,textarea,summary')].filter(n => !tray.contains(n) && !n.disabled
        && !n.closest('[inert],.sr-only') && n.checkVisibility({opacityProperty: true, visibilityProperty: true}) && n.getBoundingClientRect().height > 1);
    const seen = all.filter(n => {const r = n.getBoundingClientRect(), hit = document.elementsFromPoint(r.left + r.width / 2, r.top + r.height / 2);
        return hit.some(h => h === n || n.contains(h) || h.contains(n) && h.tagName === 'LABEL');});
    const name = n => (n.getAttribute('aria-label') || n.textContent || n.name || n.tagName).trim().slice(0, 60);
    return {controls: all.length, messages: over.length, covered: seen.filter(n => {const r = n.getBoundingClientRect();
        return over.some(t => r.left < t.right && r.right > t.left && r.top < t.bottom && r.bottom > t.top);}).map(name)};}"""
# To the end of everything that scrolls.
TO_END = """root => {for (const n of [document.scrollingElement, root, ...root.querySelectorAll('*')])
    if (n.scrollHeight > n.clientHeight + 1 && (n === document.scrollingElement || /auto|scroll/.test(getComputedStyle(n).overflowY))) n.scrollTop = n.scrollHeight;}"""
LAST = """root => {const all = [...root.querySelectorAll('button,a[href]')].filter(n => !n.disabled && !n.closest('#toast-tray,[inert],.sr-only')
    && n.checkVisibility({visibilityProperty: true}) && n.getBoundingClientRect().height > 1);
    all.sort((a, b) => a.getBoundingClientRect().bottom - b.getBoundingClientRect().bottom); return all.at(-1);}"""


def box(control):
    return control.evaluate('n => {const r = n.getBoundingClientRect(); return [r.left, r.top, r.width, r.height].map(Math.round);}')


def under_the_messages(page, control):
    """Scrolled so that `control` lies where the next message appears, just above the footer."""
    control.evaluate("""n => {const r = n.getBoundingClientRect(), foot = document.querySelector('.app-footer').getBoundingClientRect().top;
        scrollBy({top: r.top + r.height / 2 - (foot - 40), behavior: 'instant'});}""")
    page.evaluate(FRAMES)


def to_end(page, root):
    """Scrolled to its end, and the messages placed for it."""
    root.evaluate(TO_END)
    page.evaluate(FRAMES)
    root.evaluate(TO_END)  # the room may have been given in between
    page.evaluate(FRAMES)


def on_phone(browser, live_server, h, width, height, role='staff', **options):
    published(h)
    notice(h, {'roles': ['staff']}, name='A required notice', importance='must_acknowledge')
    notify_all(h, h.seed['identities'][role])
    return sign_in(browser, live_server, role, viewport={'width': width, 'height': height}, **options)


@pytest.mark.parametrize('role', PAGES)
@pytest.mark.parametrize('width,height,text', SCREENS)
def test_every_phone_pages_last_control_can_be_pressed_while_messages_show(browser, live_server, h, width, height, text, role):
    context, page = on_phone(browser, live_server, h, width, height, role)
    try:
        problems, checked = {}, set()
        for key in PAGES[role]:
            navigate(page, key)
            if text:
                page.evaluate('size => {document.documentElement.style.fontSize = size;}', text)
            reads_settled(page)
            for words in (['Swap rota change in review'], ['Swap rota change in review', 'Your leave request was sent to the approver']):
                page.evaluate("() => document.querySelectorAll('#toast-tray .toast-close').forEach(b => b.click())")
                page.evaluate(SAY, words)
                main = page.locator('#main')
                to_end(page, main)
                found = main.evaluate(CONTROLS)
                assert found['messages'] == len(words), (key, found)
                if not found['controls']:
                    continue
                checked.add(key)
                if found['covered']:
                    problems[f'{key}, {len(words)}'] = found['covered']
                last = main.evaluate_handle(LAST).as_element()
                last.click(trial=True)
        assert not problems
        assert checked >= {'home', 'inbox', 'requests'}, checked
        if role != 'staff':
            return
        navigate(page, 'home')
        page.evaluate(SAY, ['Swap rota change in review'])
        to_end(page, page.locator('#main'))
        page.get_by_role('button', name='I acknowledge: A required notice', exact=True).click()
        expect(page.get_by_role('button', name='I acknowledge: A required notice', exact=True)).to_have_count(0)
    finally:
        context.close()


def test_nothing_on_the_page_moves_when_a_message_arrives_or_leaves(browser, live_server, h):
    context, page = on_phone(browser, live_server, h, 390, 568)
    try:
        navigate(page, 'home')
        reads_settled(page)
        main = page.locator('#main')
        end = 'document.scrollingElement.scrollHeight'
        to_end(page, main)
        acknowledge = page.get_by_role('button', name='I acknowledge: A required notice', exact=True)
        before, height = box(acknowledge), page.evaluate(end)
        page.evaluate(SAY, ['Swap rota change in review'])
        page.evaluate(FRAMES)
        assert box(acknowledge) == before
        to_end(page, main)
        clear = box(acknowledge)
        assert clear[1] < before[1]  # scrolled clear of the message
        page.clock.run_for(15000)  # the message goes by itself
        expect(page.locator('#toast-tray .toast')).to_have_count(0)
        page.evaluate(FRAMES)
        assert box(acknowledge) == clear
        # Scrolled up, the room is taken back.
        page.evaluate('() => scrollTo(0, 0)')
        page.wait_for_function(f'height => {end} === height', arg=height)
    finally:
        context.close()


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


@pytest.mark.parametrize('width,height,text', SCREENS)
def test_a_sheets_last_controls_stay_reachable_under_messages(browser, live_server, h, width, height, text):
    context, page = on_phone(browser, live_server, h, width, height)
    try:
        navigate(page, 'requests')
        if text:
            page.evaluate('size => {document.documentElement.style.fontSize = size;}', text)
        sheet = new_request(page, 'Leave')
        reads_settled(page)
        page.evaluate(SAY, ['Swap rota change in review', 'Your leave request was sent to the approver'])
        expect(sheet.locator('#toast-tray .toast')).to_have_count(2)
        to_end(page, sheet)
        found = sheet.evaluate(CONTROLS)
        assert found['controls'] and not found['covered'], found
        sheet.evaluate_handle(LAST).as_element().click(trial=True)
    finally:
        context.close()


def test_a_message_behind_the_open_keyboard_waits_until_it_can_be_read(browser, live_server, h):
    context, page = on_phone(browser, live_server, h, 390, 844)
    try:
        page.evaluate("""() => {window.shown = 400; Object.defineProperty(window.visualViewport, 'height', {configurable: true, get: () => window.shown});}""")
        page.evaluate(SAY, ['Swap rota change in review'])
        message = page.locator('#toast-tray .toast')
        page.clock.run_for(30000)
        expect(message).to_have_count(1)
        page.evaluate('() => {window.shown = innerHeight;}')
        page.clock.run_for(3500)
        expect(message).to_have_count(0)
    finally:
        context.close()
