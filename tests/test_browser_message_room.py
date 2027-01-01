"""On a phone a message never keeps a control out of reach (issue 4121): what it lies over gets room at its end, and nothing
on the screen moves when a message arrives or leaves."""
from itertools import combinations

import pytest
from playwright.sync_api import expect

from .test_announcement_receipts import notice
from .test_browser import browser, holding, live_server, navigate, reads_settled, sign_in, wait_held  # noqa: F401
from .test_browser_inbox import notify_all
from .test_browser_requests import new_request, published
from .test_browser_rule_catalogue import catalogue_rule, flag, line

pytestmark = pytest.mark.browser
ACKNOWLEDGE = 'I acknowledge: A required notice'
FRAMES = '() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))'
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
# From the end, scrolled up a little at a time, until a press on the middle of the control reaches it: no message lies there, nor
# a bar of the page. A card's own words lie over its open button and pass the press on.
REACHED = """async root => {const last = """ + LAST + """, frame = () => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)));
    let n;
    for (let step = 0; step < 20; step++) {
        if (!n?.isConnected) n = last(root);  // a live redraw can replace the control between frames
        if (!n) return false;
        const card = n.closest('li,article,.dt-card') || n, r = n.getBoundingClientRect(), hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
        if (hit && (n.contains(hit) || card.contains(hit))) return true;
        let s = n.parentElement; while (s && !(s.scrollHeight > s.clientHeight + 1 && /auto|scroll/.test(getComputedStyle(s).overflowY))) s = s.parentElement;
        s ||= document.scrollingElement;
        s.scrollTop -= 16; await frame();}
    return false;}"""


def box(control):
    return control.evaluate('n => {const r = n.getBoundingClientRect(); return [r.left, r.top, r.width, r.height].map(Math.round);}')


def home_drawn(page, held=()):
    """The current page has drawn after its reads. Home cards draw a little after their reply, and other pages can have the
    same waiting markers: reads_settled alone is too early to measure layout."""
    reads_settled(page, held)
    page.wait_for_function("() => {const main=document.querySelector('#main'); return main && (main.querySelector('.home-card') || main.children.length) && !main.querySelector(':is(.loading,[data-waiting],[aria-busy=true])');}")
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
            home_drawn(page)
            for words in (['Swap rota change in review'], ['Swap rota change in review', 'Your leave request was sent to the approver']):
                page.evaluate("() => document.querySelectorAll('#toast-tray .toast-close').forEach(b => b.click())")
                page.evaluate(SAY, words)
                main = page.locator('#main')
                to_end(page, main)
                found = main.evaluate(CONTROLS)
                assert found['messages'] == (1 if height < 480 else len(words)), (key, found)
                if not found['controls']:
                    continue
                checked.add(key)
                if found['covered']:
                    problems[f'{key}, {len(words)}'] = found['covered']
                if not main.evaluate(REACHED):
                    problems[f'{key}, {len(words)}'] = 'the last control cannot be reached'
        assert not problems
        assert checked >= {'home', 'inbox', 'requests'}, checked
        if role != 'staff':
            return
        navigate(page, 'home')
        page.evaluate(SAY, ['Swap rota change in review'])
        to_end(page, page.locator('#main'))
        page.get_by_role('button', name=ACKNOWLEDGE, exact=True).click()
        expect(page.get_by_role('button', name=ACKNOWLEDGE, exact=True)).to_have_count(0)
    finally:
        context.close()


def test_nothing_on_the_page_moves_when_a_message_arrives_or_leaves(browser, live_server, h):
    context, page = on_phone(browser, live_server, h, 390, 568)
    try:
        navigate(page, 'home')
        home_drawn(page)
        main = page.locator('#main')
        end = 'document.scrollingElement.scrollHeight'
        to_end(page, main)
        acknowledge = page.get_by_role('button', name=ACKNOWLEDGE, exact=True)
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


def test_a_table_that_scrolls_in_a_fixed_page_keeps_its_height_under_a_message_and_its_rows_after_it(browser, live_server, h):
    """A rule's page is as tall as the window and only its table of lines scrolls: a message takes no height from it, and once
    it is dismissed the first and the last line can be pressed."""
    flag(h)
    catalogue_rule(h, 'duties_per_week', [line({'max': {'value': 5}}, weekdays=list(days), note=f'Days {days}') for days in list(combinations(range(7), 2))[:12]])
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 390, 'height': 900})
    try:
        page.evaluate("""async () => {const me = await fetch('/api/me').then(r => r.json());
            localStorage.setItem('rota.table.' + me.identity_id + '.' + me.department.id + '.rule-line-db', JSON.stringify({layout: 'table', chosen: true}));}""")
        # The page has its lines checked a moment after it opens, and draws the table again with the answer: that is awaited.
        check = '**/api/rules/catalogue/duties_per_week/check'
        table = page.locator('#main .dt-body > .table-scroll')
        cells = table.locator('tbody tr[data-row] [aria-label^="Max: "]')
        with holding(page) as held:
            held.hold(check)
            navigate(page, 'rules/duties_per_week')
            expect(cells).to_have_count(12)
            wait_held(page, held[check])
            table.evaluate("n => {n.dataset.unchecked = '';}")
            held.release(check)
        expect(table.and_(page.locator(':not([data-unchecked])'))).to_have_count(1)
        expect(cells).to_have_count(12)
        reads_settled(page)
        before = box(table)

        def both_ends_can_be_pressed():
            table.evaluate('n => {n.scrollTop = 0; n.scrollLeft = 0;}')
            page.evaluate(FRAMES)
            cells.first.click(trial=True, timeout=5000)
            table.evaluate('n => {n.scrollTop = n.scrollHeight;}')
            page.evaluate(FRAMES)
            cells.last.click(trial=True, timeout=5000)

        both_ends_can_be_pressed()
        page.evaluate(SAY, ['Swap rota change in review'])
        page.evaluate(FRAMES)
        assert box(table) == before
        page.locator('#toast-tray').get_by_role('button', name='Dismiss message', exact=True).click()
        expect(page.locator('#toast-tray .toast')).to_have_count(0)
        page.evaluate(FRAMES)
        assert box(table) == before
        both_ends_can_be_pressed()
        assert page.locator('[data-message-room]').count() == 0
    finally:
        context.close()


def test_a_page_that_never_scrolled_gives_the_room_back_when_the_message_goes(browser, live_server, h):
    """At its top a page can lose the room without moving, so it does so at once; the first and the last control stay in reach."""
    context, page = on_phone(browser, live_server, h, 390, 568)
    try:
        navigate(page, 'home')
        home_drawn(page)
        page.evaluate('() => scrollTo(0, 0)')
        end = 'document.scrollingElement.scrollHeight'
        height = page.evaluate(end)
        first, last = page.locator('#main').locator('button:visible, a[href]:visible').first, page.get_by_role('button', name=ACKNOWLEDGE, exact=True)
        page.evaluate(SAY, ['Swap rota change in review'])
        page.evaluate(FRAMES)
        assert page.evaluate(end) > height
        page.locator('#toast-tray').get_by_role('button', name='Dismiss message', exact=True).click()
        expect(page.locator('#toast-tray .toast')).to_have_count(0)
        page.wait_for_function(f'height => {end} === height', arg=height)
        first.click(trial=True)
        last.click(trial=True)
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
        expect(sheet.locator('#toast-tray .toast:not([hidden])')).to_have_count(1 if height < 480 else 2)
        to_end(page, sheet)
        found = sheet.evaluate(CONTROLS)
        assert found['controls'] and not found['covered'], found
        assert sheet.evaluate(REACHED)
    finally:
        context.close()


@pytest.mark.parametrize('lines', [2, 14], ids=['short', 'nearly-full'])
def test_a_sheet_that_does_not_scroll_keeps_its_place_when_a_message_comes_and_goes(browser, live_server, h, lines):
    context, page = on_phone(browser, live_server, h, 390, 568)
    try:
        page.evaluate("""async lines => {const {showDialog} = await importBundle('dom.js');
            showDialog('Short sheet', '', body => {for (let i = 0; i < lines; i++) {const p = document.createElement('p'); p.textContent = 'Line'; body.append(p);}
                const b = document.createElement('button'); b.className = 'button'; b.textContent = 'Last control'; body.append(b);});}""", lines)
        sheet, last = page.get_by_role('dialog', name='Short sheet'), page.get_by_role('button', name='Last control', exact=True)
        sheet.evaluate("n => Promise.allSettled(n.getAnimations({subtree: true}).map(a => a.finished))")
        before = box(sheet), box(last)
        page.evaluate(SAY, ['Swap rota change in review'])
        page.evaluate(FRAMES)
        assert (box(sheet), box(last)) == before
        to_end(page, sheet)
        found = sheet.evaluate(CONTROLS)
        assert found['messages'] == 1 and not found['covered'], found
        last.click(trial=True)
        shown = box(sheet), box(last)
        page.clock.run_for(15000)
        expect(page.locator('#toast-tray .toast')).to_have_count(0)
        page.evaluate(FRAMES)
        assert (box(sheet), box(last)) == shown
        sheet.locator('.dialog-body').evaluate('n => {n.scrollTop = 0;}')
        page.wait_for_function("() => !document.querySelector('[data-message-room]')")
        assert (box(sheet), box(last)) == before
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


def test_a_refusal_that_stays_keeps_its_room_until_it_is_closed(browser, live_server, h):
    """A refused step's reason never times out. As long as it shows, the last control can be scrolled clear of it, also
    after the keyboard was open; once it is closed, its room goes as well."""
    context, page = on_phone(browser, live_server, h, 390, 568)
    try:
        navigate(page, 'home')
        home_drawn(page)
        page.evaluate("""() => {window.shown = innerHeight; Object.defineProperty(window.visualViewport, 'height', {configurable: true, get: () => window.shown});}""")
        page.evaluate("""async () => {const {notify} = await importBundle('dom.js');
            notify('This rota changed while it was read, so it was not submitted.', 'error', undefined, undefined, undefined, {stay: true});}""")
        message, main = page.locator('#toast-tray .toast'), page.locator('#main')
        reads_settled(page)

        def clear():
            expect(message).to_have_count(1)
            to_end(page, main)
            found = main.evaluate(CONTROLS)
            assert found['messages'] == 1 and found['controls'] and not found['covered'], found
            # A background Home refresh can replace the notice while Playwright checks stability.
            # Verify it really is bottommost, then follow that exact button through the redraw.
            assert main.evaluate(f"root => ({LAST})(root).getAttribute('aria-label')") == ACKNOWLEDGE
            main.get_by_role('button', name=ACKNOWLEDGE, exact=True).click(trial=True)
            expect(page.locator('[data-message-room]')).to_have_count(1)

        clear()
        page.clock.run_for(60_000)
        clear()
        page.evaluate('() => {window.shown = 250;}')  # the keyboard opens, and closes a minute later
        page.clock.run_for(60_000)
        expect(message).to_have_count(1)
        page.evaluate('() => {window.shown = innerHeight;}')
        page.clock.run_for(60_000)
        clear()
        message.get_by_role('button', name='Dismiss message').click()
        expect(message).to_have_count(0)
        page.evaluate('() => scrollTo({top: 0, behavior: "instant"})')
        expect(page.locator('[data-message-room]')).to_have_count(0)
    finally:
        context.close()
