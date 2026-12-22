"""A press on Publish… or Submit for review… ends in its dialog or a plain message, whatever lands while it reads: the read
its dialog waits for is held, the page is changed under it, and the read is let go."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, holding, live_server, navigate, sign_in, wait_held, wait_until  # noqa: F401

pytestmark = pytest.mark.browser
EVENTS = re.compile(r'/api/events(\?|$)')
FIX_LIST = re.compile(r'/api/workspaces/[^/]+/fix-list\b')
OVERLAPS = re.compile(r'/api/schedule/overlaps\?')  # read once by each opening of the dialog, and by nothing else here
WEEK = 'schedule/week/2026-10-04?edit={}'


def approved(h, name='Press rota'):
    w = h.lifecycle(h.shift(h.workspace(name))['workspace'], 'submit')['workspace']
    return h.lifecycle(w, 'approve', 'approver')['workspace']


def live_change(page, h, w):
    """The live update that names `w`, as the approval's own reaches a page opened a moment before it (on the page's own
    stream, held until now)."""
    from .test_browser_autoschedule_state import one_pulse
    pulse = h.get('coordinator', '/api/pulse')
    pulse.update(activity=pulse['activity'] + 1, changes=[{'scope': 'workspace', 'id': w['id']}])
    return one_pulse(pulse)


@pytest.mark.parametrize('step,route', [('Publish', 'schedule/week/2026-10-04?edit={}'), ('Publish', 'planner/{}'),
                                        ('Publish', 'schedule/week/2026-10-04'), ('Submit', 'schedule/week/2026-10-04?edit={}')])
def test_a_live_update_of_the_rota_never_costs_a_press_its_dialog(browser, live_server, h, step, route):
    """An approval's live update lands while the Publish pressed on the approved rota reads its Fix list: the list is read
    again for the same press, which ends in its dialog. So does a Submit."""
    if step == 'Publish':
        w = approved(h)
    else:
        w = h.lifecycle(h.shift(h.workspace('Press rota'))['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        with holding(page) as held:
            held.hold(EVENTS)
            page.reload()
            navigate(page, route.format(w['id']))
            press = page.get_by_role('button', name=f'{step}…' if step == 'Publish' else 'Submit for review…', exact=True)
            expect(press).to_be_enabled()
            wait_held(page, held[EVENTS])
            held.hold(FIX_LIST)
            press.click()
            wait_held(page, held[FIX_LIST])
            before = page.locator('#schedule-view').element_handle()
            held[EVENTS].pop().fulfill(status=200, content_type='text/event-stream', body=live_change(page, h, w))
            page.wait_for_function('g => !g.isConnected', arg=before)
            held.release(FIX_LIST)
            title = f"Publish {w['name']}" if step == 'Publish' else f"Submit {w['name']} for review"
            expect(page.get_by_role('dialog', name=title, exact=True)).to_be_visible()
            expect(page.locator('#toast-tray .toast')).to_have_count(0)
    finally:
        context.close()


def test_a_redraw_between_press_and_release_never_loses_the_press(browser, live_server, h):
    """The top bar is drawn again (a live update) while the mouse is down on Publish: letting go still opens the dialog."""
    w = approved(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        with holding(page) as held:
            held.hold(EVENTS)
            page.reload()
            navigate(page, f"schedule/week/2026-10-04?edit={w['id']}")
            press = page.get_by_role('button', name='Publish…', exact=True)
            expect(press).to_be_enabled()
            wait_held(page, held[EVENTS])
            old, box = press.element_handle(), press.bounding_box()
            page.mouse.move(box['x'] + box['width'] / 2, box['y'] + box['height'] / 2)
            page.mouse.down()
            held[EVENTS].pop().fulfill(status=200, content_type='text/event-stream', body=live_change(page, h, w))
            page.wait_for_function('b => !b.isConnected', arg=old)
            page.mouse.up()
            expect(page.get_by_role('dialog', name=f"Publish {w['name']}", exact=True)).to_be_visible()
    finally:
        context.close()


def pressed(page, press):
    """The mouse goes down on `press`; the button and the middle of it, where it is let go."""
    node, box = press.element_handle(), press.bounding_box()
    x, y = box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    return node, x, y


@pytest.mark.parametrize('role,words,stage', [('coordinator', 'Publish…', 'approved'), ('coordinator', 'Submit for review…', 'draft'),
                                              ('approver', 'Approve rota', 'submitted'), ('approver', 'Return to coordinator', 'submitted')])
def test_a_press_let_go_over_another_rotas_same_button_does_nothing_and_says_so(browser, live_server, h, role, words, stage):
    """The page moves to rota B while the mouse is down on rota A's button: B's button, in the same place with the same
    words, was never pressed. The next press on it is B's own."""
    rotas = []
    for name in ('Press rota A', 'Press rota B'):
        w = h.shift(h.workspace(name))['workspace']
        rotas.append(approved(h, name) if stage == 'approved' else h.lifecycle(w, 'submit' if stage == 'submitted' else 'validate')['workspace'])
    a, b = rotas
    context, page = sign_in(browser, live_server, role)
    try:
        navigate(page, WEEK.format(a['id']))
        press = page.get_by_role('button', name=words, exact=True)
        expect(press).to_be_enabled()
        old, x, y = pressed(page, press)
        reads = []
        page.on('request', lambda r: reads.append(r.url) if OVERLAPS.search(r.url) else None)
        page.evaluate('to => {location.hash = to;}', WEEK.format(b['id']))
        page.wait_for_function('b => !b.isConnected', arg=old)
        expect(page.locator('.topbar h1')).to_have_text(b['name'])
        expect(press).to_be_enabled()
        assert page.evaluate("([x, y]) => document.elementFromPoint(x, y)?.closest('button')?.textContent || ''", [x, y]).strip()[:6] == words[:6]
        page.mouse.up()
        expect(page.locator('#toast-tray .toast').filter(has_text='The page changed while you pressed, so nothing was done.')).to_be_visible()
        assert page.locator('dialog[open]').count() == 0 and reads == []
        press.click()
        expect(page.locator('dialog[open]')).to_have_count(1)
        if stage != 'submitted':
            expect(page.get_by_role('dialog', name=re.compile(re.escape(b['name'])))).to_be_visible()
    finally:
        context.close()


def busy_after_a_redraw(page, h, held, w, words):
    """`words` pressed, its Fix list read held, and the bar drawn again by a live update meanwhile: the new button."""
    held.hold(EVENTS)
    page.reload()
    navigate(page, WEEK.format(w['id']))
    press = page.get_by_role('button', name=words, exact=True)
    expect(press).to_be_enabled()
    wait_held(page, held[EVENTS])
    held.hold(FIX_LIST)
    old = press.element_handle()
    press.click()
    wait_held(page, held[FIX_LIST])
    held[EVENTS].pop().fulfill(status=200, content_type='text/event-stream', body=live_change(page, h, w))
    page.wait_for_function('b => !b.isConnected', arg=old)
    expect(press).to_have_attribute('aria-busy', 'true')
    expect(press).to_contain_text('Checking…')
    return press


@pytest.mark.parametrize('step,by', [('Publish', 'mouse'), ('Publish', 'keyboard'), ('Publish', 'touch'), ('Submit', 'mouse')])
def test_a_second_press_on_the_redrawn_button_joins_the_first(browser, live_server, h, step, by):
    """The button drawn again while its dialog is being read is still busy: pressing it starts no second set of reads and
    opens no second dialog, and it comes back once the dialog is there."""
    w = approved(h) if step == 'Publish' else h.lifecycle(h.shift(h.workspace('Press rota'))['workspace'], 'validate')['workspace']
    words = 'Publish…' if step == 'Publish' else 'Submit for review…'
    context, page = sign_in(browser, live_server, 'coordinator', **({'has_touch': True} if by == 'touch' else {}))
    try:
        overlaps = []
        with holding(page) as held:
            page.on('request', lambda r: overlaps.append(r.url) if OVERLAPS.search(r.url) else None)
            press = busy_after_a_redraw(page, h, held, w, words)
            box = press.bounding_box()
            x, y = box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
            if by == 'keyboard':
                press.focus()
                page.keyboard.press('Enter')
            elif by == 'touch':
                page.touchscreen.tap(x, y)
            else:
                page.mouse.click(x, y)
            expect(page.locator('#toast-tray .toast').filter(has_text='Checking…')).to_be_visible()  # it says what it is doing
            held.release(FIX_LIST)
            title = f"Publish {w['name']}" if step == 'Publish' else f"Submit {w['name']} for review"
            expect(page.get_by_role('dialog', name=title, exact=True)).to_be_visible()
            expect(page.locator('dialog[open]')).to_have_count(1)
        page.keyboard.press('Escape')
        expect(page.locator('dialog[open]')).to_have_count(0)
        expect(press).not_to_have_attribute('aria-busy', 'true')
        expect(press).to_be_enabled()
        # A later press opens the dialog again, from the second set of reads there has been: the joined press made none.
        press.click()
        expect(page.get_by_role('dialog', name=title, exact=True)).to_be_visible()
        expect(page.locator('dialog[open]')).to_have_count(1)
        assert len(overlaps) == 2, overlaps
    finally:
        context.close()


def test_a_failed_read_gives_the_redrawn_button_back(browser, live_server, h):
    w = approved(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        with holding(page) as held:
            press = busy_after_a_redraw(page, h, held, w, 'Publish…')
            held.hold(OVERLAPS)  # nothing more of this opening is asked
            for route in held[FIX_LIST]:
                route.fulfill(status=503, content_type='application/json', body='{"error":{"code":"UNAVAILABLE","message":"Synthetic outage"}}')
            held.routes[FIX_LIST].clear()
            expect(page.locator('#toast-tray .toast').filter(has_text='Couldn’t load the rota’s checks')).to_be_visible(timeout=30000)
            expect(press).not_to_have_attribute('aria-busy', 'true')
            expect(press).to_be_enabled()
            expect(press).to_have_text('Publish…')
            assert page.locator('dialog[open]').count() == 0
        press.click()
        expect(page.get_by_role('dialog', name=f"Publish {w['name']}", exact=True)).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize('way,end', [('page', 'requestfailed'), ('rota', 'requestfinished')])
def test_a_press_left_behind_is_given_up_and_the_way_back_starts_afresh(browser, live_server, h, way, end):
    """Left while its dialog is being read, and come back to: the button is free at once, and the press that was left opens
    nothing over the page, whichever way its read ends: aborted (another page) or answered (another rota, whose
    Schedule keeps the reads on their way)."""
    w = approved(h)
    away = 'people' if way == 'page' else WEEK.format(approved(h, 'Another rota')['id'])
    context, page = sign_in(browser, live_server, 'coordinator', route=WEEK.format(w['id']))
    try:
        ended = []
        for event in ('requestfailed', 'requestfinished'):
            page.on(event, lambda r, event=event: ended.append(event) if OVERLAPS.search(r.url) else None)
        with holding(page) as held:
            press = page.get_by_role('button', name='Publish…', exact=True)
            expect(press).to_be_enabled()
            held.hold(OVERLAPS)
            press.click()
            wait_held(page, held[OVERLAPS])
            navigate(page, away)
            navigate(page, WEEK.format(w['id']))
            expect(page.locator('.topbar h1')).to_have_text(w['name'])
            expect(press).to_be_enabled()
            expect(press).not_to_have_attribute('aria-busy', 'true')
            if way == 'rota':
                with page.expect_response(re.compile(r'/api/workspaces/[^/?]+\?view=compact')):  # that press's last read, after this one
                    held.release(OVERLAPS)
            else:
                held.release(OVERLAPS)
            wait_until(page, lambda: ended, 'the read of the press that was left never ended')
            assert ended == [end]
            page.evaluate('() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))')
            assert page.locator('dialog[open]').count() == 0
            press.click()
            expect(page.get_by_role('dialog', name=f"Publish {w['name']}", exact=True)).to_be_visible()
            expect(page.locator('dialog[open]')).to_have_count(1)
    finally:
        context.close()


def test_an_approved_rota_that_goes_out_of_date_while_it_is_read_opens_no_dialog(browser, live_server, h):
    """A rule changes after the Fix list was read and before the last read lands: the dialog never opens on the old facts,
    and the page shows what is needed now."""
    w = approved(h)
    context, page = sign_in(browser, live_server, 'coordinator', route=WEEK.format(w['id']))
    try:
        with holding(page) as held:
            held.hold(OVERLAPS)
            with page.expect_response(FIX_LIST):
                page.get_by_role('button', name='Publish…', exact=True).click()
            wait_held(page, held[OVERLAPS])
            h.policy({'kind': 'max_hours', 'hours': 100, 'window': 'week'})
            held.release(OVERLAPS)
            expect(page.locator('#toast-tray .toast').filter(has_text='changed since it was approved, so it can’t be published as it is')).to_be_visible()
            assert page.locator('dialog[open]').count() == 0
            expect(page.locator('.topbar .rota-status')).to_have_text('Needs resubmitting')
            expect(page.get_by_role('button', name='Publish…', exact=True)).to_have_count(0)
            expect(page.get_by_role('button', name='Reopen as draft', exact=True)).to_be_visible()
    finally:
        context.close()
