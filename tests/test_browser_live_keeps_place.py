"""A live update of another person's change keeps the reader's place: Home changes in place, with no blank frame and no
placeholder over what is shown (issue 3994). So do the Inbox and the phone Schedule."""
import json
import re
import uuid

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .test_announcement_receipts import notice
from .test_browser_agenda_and_staff_dock import _publish_colliding_names
from .test_browser import PAGE_LOAD_MS, browser, holding, live_server, navigate, pause_clock, reads_settled, reads_settled_in_press, reconnect, route_fetch, sign_in, wait_held, wait_until  # noqa: F401
from .test_browser_live_scopes import RECORD_PULSES, command
from .test_browser_requests import day, leave

pytestmark = pytest.mark.browser

PHONE, DESKTOP = {'width': 390, 'height': 844}, {'width': 1280, 'height': 600}
READING = 'Reading notice 7'
# Every frame from now on: placeholders on the page, whether the notice being read is there, and how far it moved.
WATCH = """name => {
  const row = () => [...document.querySelectorAll('#main .home-notice-list>li')].find(n => n.textContent.includes(name));
  const from = row().getBoundingClientRect().top; window.placeFrames = [];
  const step = () => {const now = row();
    window.placeFrames.push({loading: document.querySelectorAll('#main .loading').length, shown: !!now,
      moved: now ? Math.round(Math.abs(now.getBoundingClientRect().top - from)) : null,
      actions: document.querySelectorAll('.topbar .page-actions button').length,
      focus: document.activeElement.getAttribute('aria-label') || document.activeElement.tagName});
    requestAnimationFrame(step);};
  step();}"""


def staff_reading(browser, live_server, h, size):
    """Staff on a scrolled Home with every notice open, the focus on a button above, and a coordinator elsewhere."""
    for i in range(12):
        notice(h, {'roles': ['staff']}, name=f'Reading notice {i}')
    notice(h, {'roles': ['staff']}, name='Rule to accept', importance='must_acknowledge')
    planner = sign_in(browser, live_server, 'coordinator')[1]
    context, page = sign_in(browser, live_server, 'staff', size, phone_notice=True)
    context.add_init_script(RECORD_PULSES)
    page.reload()
    expect(page.locator('#main[data-loaded-view=home]')).to_have_count(1, timeout=PAGE_LOAD_MS)
    page.get_by_role('button', name='Show all 13 notices').click()
    expect(page.locator('#main .loading')).to_have_count(0)
    page.wait_for_function('() => window.livePulses.length > 0', timeout=15000)
    page.get_by_role('button', name='I acknowledge: Rule to accept').focus()
    page.locator('.home-notice-list>li', has_text=READING).evaluate(
        "n => scrollTo(0, scrollY + n.getBoundingClientRect().top - document.querySelector('.topbar').getBoundingClientRect().bottom - 20)")
    assert page.evaluate('scrollY') > 100
    page.evaluate(WATCH, READING)
    return planner, context, page


def add_notice(planner, page, name='Brand new rule', importance='must_acknowledge'):
    """The other person's change; returns once this page has heard of it."""
    since = page.evaluate('window.livePulses.length')
    command(planner, 'catalogue.create', {'catalogue': 'department_content', 'reason': 'Tell the team', 'value': {
        'name': name, 'description': 'Synthetic notice', 'starts_on': '2020-01-01', 'kind': 'announcement',
        'audience': {'roles': ['staff']}, 'importance': importance}})
    page.wait_for_function('since => window.livePulses.slice(since).some(p => (p.changes || []).length)', arg=since, timeout=15000)
    page.clock.run_for(400)  # the pushed pulse's burst window (app.ts queuePulse)


def assert_undisturbed(page):
    frames = page.evaluate('window.placeFrames')
    bad = [f for f in frames if f['loading'] or not f['shown'] or f['moved'] > 1 or not f['actions']
           or f['focus'] != 'I acknowledge: Rule to accept']
    assert frames and not bad, json.dumps(bad[:5])


def notices(page):
    return page.locator('#main .home-notice-list>li')


@pytest.mark.parametrize('size', [PHONE, DESKTOP], ids=['phone', 'desktop'])
def test_another_persons_change_updates_home_without_moving_the_reader(browser, live_server, h, size):
    planner, context, page = staff_reading(browser, live_server, h, size)
    try:
        add_notice(planner, page)  # above the notice being read, and one more row in Needs you
        expect(notices(page).filter(has_text='Brand new rule')).to_have_count(1)
        expect(notices(page)).to_have_count(14)  # Show all stays pressed
        expect(page.locator('.home-needs')).to_contain_text('Brand new rule')
        expect(page.locator('#main .loading')).to_have_count(0)
        assert_undisturbed(page)
        page.get_by_role('button', name='I acknowledge: Brand new rule').click()  # the new card works
        expect(notices(page).filter(has_text='Brand new rule').get_by_text('Acknowledged', exact=True)).to_be_visible()
    finally:
        context.close()
        planner.context.close()


def test_a_slow_card_keeps_what_it_showed_until_it_answers(browser, live_server, h):
    planner, context, page = staff_reading(browser, live_server, h, PHONE)
    held = []
    try:
        page.route('**/api/content?*', lambda route: held.append((route, route_fetch(route))))
        add_notice(planner, page)
        wait_held(page, held)
        page.clock.run_for(5000)  # past the wait for slow cards: the rest of Home has changed around it
        assert_undisturbed(page)
        expect(notices(page)).to_have_count(13)
        route, reply = held.pop()
        route.fulfill(response=reply)
        expect(notices(page)).to_have_count(14)
        assert_undisturbed(page)
    finally:
        context.close()
        planner.context.close()


def test_a_failed_background_read_keeps_home_and_says_it_is_out_of_date(browser, live_server, h):
    planner, context, page = staff_reading(browser, live_server, h, PHONE)
    try:
        page.route('**/api/content?*', lambda route: route.fulfill(status=503, json={'error': {'code': 'UNAVAILABLE', 'message': 'Fictional outage'}}))
        add_notice(planner, page)
        expect(page.locator('#main>.stale-banner')).to_contain_text('Couldn’t refresh')
        expect(notices(page)).to_have_count(13)
        expect(page.locator('#main .loading')).to_have_count(0)
    finally:
        context.close()
        planner.context.close()


def test_a_background_update_never_keeps_what_the_reader_may_no_longer_see(browser, live_server, h):
    planner, context, page = staff_reading(browser, live_server, h, PHONE)
    held = []
    try:
        page.route('**/api/content?*', lambda route: route.fulfill(status=403, json={'error': {'code': 'FORBIDDEN', 'message': 'Not allowed'}}))
        add_notice(planner, page, 'First change')
        expect(notices(page)).to_have_count(0)  # refused now: gone, not kept
        expect(page.locator('#main')).not_to_contain_text(READING)
        # Signing out while an update is still reading clears Home at once; the late answer draws nothing.
        page.unroute('**/api/content?*')
        page.route('**/api/content?*', lambda route: held.append((route, route_fetch(route))))
        add_notice(planner, page, 'Second change')
        wait_held(page, held)
        page.get_by_role('button', name=re.compile('^Account menu, ')).click()
        page.get_by_role('menuitem', name='Sign out', exact=True).click()
        expect(page.locator('#main .home-card')).to_have_count(0)
        route, reply = held.pop()
        route.fulfill(response=reply)
        page.clock.run_for(5000)
        expect(page.locator('.home-card')).to_have_count(0)
    finally:
        context.close()
        planner.context.close()


def message(h, title):
    with transaction(h.app.state.engine, write=True) as db:
        event = m.Outbox(department_id=h.seed['department_id'], event_key=str(uuid.uuid4()), kind='request', payload={},
                         state='available_in_app', next_attempt_at=m.now())
        db.add(event)
        db.flush()
        db.add(m.Notification(outbox_id=event.id, identity_id=h.seed['identities']['staff'], title=title, message='Fictional message'))


WATCH_ROW = """([selector, name]) => {
  const row = () => [...document.querySelectorAll(selector)].find(n => n.textContent.includes(name));
  row().scrollIntoView({block: 'center'}); const from = row().getBoundingClientRect().top; window.placeFrames = [];
  const step = () => {window.placeFrames.push([document.querySelectorAll('#main .loading').length,
      row() ? Math.round(Math.abs(row().getBoundingClientRect().top - from)) : null]); requestAnimationFrame(step);};
  step(); return scrollY;}"""


def assert_row_stayed(page):
    bad = [f for f in page.evaluate('window.placeFrames') if f[0] or f[1] is None or f[1] > 1]
    assert not bad, bad[:5]


def test_a_new_message_does_not_push_the_one_being_read(browser, live_server, h):
    for i in range(20):
        message(h, f'Synthetic message {i:02d}')
    context, page = sign_in(browser, live_server, 'staff', PHONE, phone_notice=True)
    try:
        navigate(page, 'inbox')
        expect(page.locator('#main .note-item')).to_have_count(20)
        assert page.evaluate(WATCH_ROW, ['#main .note-item', 'Synthetic message 08']) > 100
        message(h, 'Newest synthetic message')
        page.clock.run_for(70_000)  # written outside the live server: the minute's check finds it (app.ts onPulse)
        expect(page.locator('#main .note-item')).to_have_count(21)
        assert_row_stayed(page)
        expect(page.locator('#main')).to_be_focused()  # the page opened with the focus; its redraw keeps that too
    finally:
        context.close()


def test_a_page_redrawn_before_its_first_frame_still_opens_with_the_focus(browser, live_server, h):
    """A page takes the focus in the frame after it is drawn. On a busy machine a live update can draw it again before
    that: the focus goes to the page that stands then, never to the one already replaced."""
    for i in range(5):
        message(h, f'Synthetic message {i:02d}')
    context, page = sign_in(browser, live_server, 'staff', PHONE, phone_notice=True)
    try:
        page.clock.run_for(500)
        reads_settled(page)
        page.evaluate("""() => {const real = requestAnimationFrame, held = []; window.requestAnimationFrame = f => held.push(f);
            window.framesGo = () => {window.requestAnimationFrame = real; held.splice(0).forEach(f => real(f));};}""")
        page.evaluate("location.hash = 'inbox'")
        expect(page.locator('#main .note-item')).to_have_count(5)
        page.evaluate("document.querySelector('#main').dataset.first = ''")
        reconnect(page)
        for _ in range(20):
            page.clock.run_for(500)
            if not page.locator('#main[data-first]').count():
                break
        expect(page.locator('#main[data-first]')).to_have_count(0)
        expect(page.locator('#main .note-item')).to_have_count(5)
        page.evaluate('framesGo()')
        page.clock.run_for(100)
        expect(page.locator('#main')).to_be_focused()
    finally:
        context.close()


@pytest.mark.parametrize('route,read', [('inbox', '**/api/notifications*'), ('requests', '**/api/requests/all*')])
def test_a_page_drawn_again_while_it_loads_opens_with_the_focus(browser, live_server, h, route, read):
    """A live update can start a second draw before the page being opened has its first answer. The second one shows the page,
    so it gives it the focus: a keyboard or a screen reader starts in the page that was opened."""
    context, page = sign_in(browser, live_server, 'staff', DESKTOP)
    try:
        page.clock.run_for(500)
        reads_settled(page)
        with holding(page) as held:
            held.hold(read)
            page.evaluate('route => {location.hash = route;}', route)
            wait_held(page, held[read])
            page.evaluate("document.querySelector('#main').dataset.first = ''")
            reconnect(page)
            wait_until(page, lambda: not page.locator('#main[data-first]').count() or page.clock.run_for(100), 'the page was never drawn again')
            held.release(read)
            expect(page.locator(f'#main[data-loaded-view={route}]:not([data-first])')).to_have_count(1)
        reads_settled(page)
        page.clock.run_for(100)
        expect(page.locator('#main')).to_be_focused()
        assert page.title().lower().startswith(route)
        assert page.evaluate('scrollY') == 0
    finally:
        context.close()


def test_the_phone_schedule_keeps_its_place(browser, live_server, h):
    _publish_colliding_names(h)
    planner = sign_in(browser, live_server, 'coordinator')[1]
    context, page = sign_in(browser, live_server, 'approver', {'width': 390, 'height': 480}, phone_notice=True)
    try:
        context.add_init_script(RECORD_PULSES)
        page.reload()
        navigate(page, 'schedule/week/2026-10-04?edit=none')
        expect(page.locator('#schedule-view .ag-item')).to_have_count(3)
        page.wait_for_function('() => window.livePulses.length > 0', timeout=15000)
        page.evaluate(WATCH_ROW, ['#schedule-view .ag-item', 'Lewis'])
        since = page.evaluate('window.livePulses.length')
        with page.expect_response(lambda r: '/api/schedule/sessions' in r.url):
            command(planner, 'availability.record', {'person_id': h.seed['people'][0], 'kind': 'recorded_leave',
                'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-05T00:00:00+02:00', 'private_reason': 'Fictional leave'})
            page.wait_for_function('since => window.livePulses.slice(since).some(p => (p.changes || []).length)', arg=since, timeout=15000)
            page.clock.run_for(400)
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule')
        assert_row_stayed(page)
    finally:
        context.close()
        planner.context.close()


def requests_page(browser, live_server, h):
    leave(h, on=day(1))
    context, page = sign_in(browser, live_server, 'approver', {'width': 1440, 'height': 900})
    navigate(page, 'requests')
    expect(page.locator('#main [data-row]')).to_have_count(1)
    return context, page


def hold_down(page, name):
    """Presses the button and keeps it down; let go away from it, it is no click."""
    box = page.locator('#main').get_by_role('button', name=name, exact=True).bounding_box()
    page.mouse.move(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
    page.mouse.down()


@pytest.mark.parametrize('meanwhile', ['nothing', 'the connection returns'])
def test_the_next_try_of_a_failed_page_waits_for_a_button_held_down(browser, live_server, h, meanwhile):
    """The pause runs out while a button is held: the page is read once it is let go, and what follows is counted from
    the end of that read (five seconds at least), never from the wait, also when the connection comes back during it."""
    context, page = requests_page(browser, live_server, h)
    asked, busy = [], {'error': {'code': 'DATABASE_UNAVAILABLE', 'message': 'Synthetic failure.'}}

    def seconds(n):  # the page's own time, which stands still while an answer is on its way
        end = page.evaluate('Date.now()') + n * 1000
        while page.evaluate('Date.now()') < end:
            page.clock.run_for(40)
            reads_settled_in_press(page)
    try:
        page.route('**/api/requests/all?for_me=1**', lambda route: (asked.append(1), route.fulfill(status=503, json=busy)))
        pause_clock(page)
        reconnect(page)
        seconds(3)
        expect(page.locator('#main > .stale-banner')).to_have_count(1)
        first = len(asked)
        hold_down(page, 'Filter')
        seconds(3.4)  # past the pause (5 to 6 s after the read failed), short of the 5 s a press may hold the page
        if meanwhile != 'nothing':
            reconnect(page)
        seconds(0.4)
        assert len(asked) == first
        page.mouse.move(5, 5)
        page.mouse.up()
        seconds(0.4)
        assert len(asked) == first + 1
        seconds(4.4)
        assert len(asked) == first + 1
        page.unroute('**/api/requests/all?for_me=1**')
        seconds(9)
        expect(page.locator('#main > .stale-banner')).to_have_count(0)
    finally:
        context.close()


def test_a_page_answered_not_available_goes_under_a_button_held_down(browser, live_server, h):
    context, page = requests_page(browser, live_server, h)
    held = []
    try:
        page.route('**/api/requests/all?**', lambda route: held.append(route))
        reconnect(page)
        wait_held(page, held)
        page.clock.run_for(300)
        hold_down(page, 'Filter')
        for route in held:
            route.fulfill(status=403, json={'error': {'code': 'FORBIDDEN', 'message': 'Not available for your role.'}})
        expect(page.locator('#main')).to_have_text('Not available for your role.')  # the button is still down
        page.mouse.up()
        expect(page.locator('#main')).to_have_text('Not available for your role.')
    finally:
        context.close()
