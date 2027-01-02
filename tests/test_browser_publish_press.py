"""A press on Publish… or Submit for review… ends in its dialog or a plain message, whatever lands while it reads: the read
its dialog waits for is held, the page is changed under it, and the read is let go."""
import re

import pytest
from playwright.sync_api import expect

from .browser_seed import seeded
from .test_browser import browser, holding, live_server, navigate, route_fetch, sign_in, wait_held, wait_until  # noqa: F401
from .test_browser_score_check import compared, score_check_on  # noqa: F401

pytestmark = pytest.mark.browser
EVENTS = re.compile(r'/api/events(\?|$)')
PULSE = re.compile(r'/api/pulse(\?|$)')
FIX_LIST = re.compile(r'/api/workspaces/[^/]+/fix-list\b')
OVERLAPS = re.compile(r'/api/schedule/overlaps\?')  # read once by each opening of the dialog, and by nothing else here
WEEK = 'schedule/week/2026-10-04?edit={}'


@seeded
def approved(h, name='Press rota'):
    w = h.lifecycle(h.shift(h.workspace(name))['workspace'], 'submit')['workspace']
    return h.lifecycle(w, 'approve', 'approver')['workspace']


def live_change(page, h, w, role='coordinator'):
    """The live update that names `w`, as the approval's own reaches a page opened a moment before it (on the page's own
    stream, held until now). `role`: whose page it is; an update with other roles is a change of access."""
    from .test_browser_autoschedule_state import one_pulse
    pulse = h.get(role, '/api/pulse')
    pulse.update(activity=pulse['activity'] + 1, changes=[{'scope': 'workspace', 'id': w['id']}])
    return one_pulse(pulse)


@pytest.mark.parametrize('step,route', [('Publish', 'schedule/week/2026-10-04'), ('Submit', WEEK)])  # the address names the rota or not
def test_a_live_update_of_the_rota_never_costs_a_press_its_dialog(browser, live_server, h, step, route):
    """An approval's live update lands while the Publish pressed on the approved rota reads its Fix list: the list is read
    again for the same press, which ends in its dialog. So does a Submit."""
    if step == 'Publish':
        w = approved(h)
    else:
        w = validated(h)
    context, page = sign_in(browser, live_server, 'coordinator', route=route.format(w['id']))
    try:
        with holding(page) as held:
            held.hold(EVENTS)
            page.reload()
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
    context, page = sign_in(browser, live_server, 'coordinator', route=WEEK.format(w['id']))
    try:
        with holding(page) as held:
            held.hold(EVENTS)
            page.reload()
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


@pytest.mark.parametrize('role,words,stage', [('coordinator', 'Submit for review…', 'draft'), ('approver', 'Approve rota', 'submitted')])
def test_a_press_let_go_over_another_rotas_same_button_does_nothing_and_says_so(browser, live_server, h, role, words, stage):
    """The page moves to rota B while the mouse is down on rota A's button: B's button, in the same place with the same
    words, was never pressed. The next press on it is B's own."""
    rotas = []
    for name in ('Press rota A', 'Press rota B'):
        w = h.shift(h.workspace(name))['workspace']
        rotas.append(h.lifecycle(w, 'submit' if stage == 'submitted' else 'validate')['workspace'])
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


@pytest.mark.parametrize('step,by', [('Submit', 'mouse'), ('Publish', 'keyboard'), ('Publish', 'touch')])
def test_a_second_press_on_the_redrawn_button_joins_the_first(browser, live_server, h, step, by):
    """The button drawn again while its dialog is being read is still busy: pressing it starts no second set of reads and
    opens no second dialog, and it comes back once the dialog is there."""
    w = approved(h) if step == 'Publish' else validated(h)
    words = 'Publish…' if step == 'Publish' else 'Submit for review…'
    context, page = sign_in(browser, live_server, 'coordinator', route=WEEK.format(w['id']), **({'has_touch': True} if by == 'touch' else {}))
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
    context, page = sign_in(browser, live_server, 'coordinator', route=WEEK.format(w['id']))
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


@pytest.mark.both_looks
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


@seeded
def validated(h, name='Press rota'):
    return h.lifecycle(h.shift(h.workspace(name))['workspace'], 'validate')['workspace']


@seeded
def ready(h, step):
    """Submit: a checked draft with one session staffed and one empty (its must-fix cause is on the Fix list)."""
    if step == 'Publish':
        return approved(h)
    w = h.shift(h.shift(h.workspace('Press rota'))['workspace'], start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', people=[])
    return h.lifecycle(w['workspace'], 'validate')['workspace']


def button_and_dialog(page, w, step='Submit'):
    return (page.get_by_role('button', name=f'{step}…' if step == 'Publish' else 'Submit for review…', exact=True),
            page.get_by_role('dialog', name=f"Publish {w['name']}" if step == 'Publish' else f"Submit {w['name']} for review", exact=True))


def go(page, w, place):
    """`w` open at one of the places its Submit or Publish can be pressed from, no session of this page's before it."""
    link = f"schedule/issues?draft={w['id']}"
    if place == 'fix list':
        page.reload()
        navigate(page, link)
    elif place in ('reload', 'fix list link'):
        navigate(page, link if place == 'fix list link' else WEEK.format(w['id']))
        page.reload()
    else:
        page.reload()
    if place == 'session panel':
        page.locator('#schedule-view button.pchip[data-assignment]').first.click()
        expect(page.locator('.wk-panel')).to_be_visible()
    elif place == 'fix panel':
        page.locator('.app-footer .fix-pills .health-pill.err:not(.score-pill)').click()
        page.locator('.popover.fix-pop').get_by_role('button', name=re.compile(r'^Open all in Fix list')).click()
        expect(page.locator('.dock-panel.fix-side')).to_be_visible()
    elif place == 'fix list':
        navigate(page, link)
        expect(page.locator('#main .fix-page')).to_be_visible()


def one_step_behind(page, answers=1):
    """The Fix list's next `answers` replies are from before the rota's last change; the revisions the server gave."""
    asked = []

    def behind(route):
        reply = route_fetch(route)
        body = reply.json()
        asked.append(body['revision'])
        if len(asked) <= answers:
            body['revision'] -= 1
            body['summary']['could'] = 99
        route.fulfill(response=reply, json=body)
    page.route(FIX_LIST, behind)
    return asked


@pytest.mark.parametrize('step,place,behind', [
    ('Publish', 'top bar', 'rota'), ('Submit', 'top bar', 'fix list'), ('Submit', 'top bar', 'rota'), ('Submit', 'reload', 'fix list'),
    ('Submit', 'session panel', 'rota'), ('Submit', 'fix panel', 'rota'), ('Submit', 'fix list', 'fix list'), ('Submit', 'fix list link', 'rota')])
def test_one_press_opens_the_dialog_from_every_place_whatever_the_page_held(browser, live_server, h, step, place, behind):
    """The Fix list answered from before the rota's last change, or the rota changed elsewhere and no live update said so:
    what is behind is read again for the same press, which ends in its dialog on the rota as it is now."""
    w = ready(h, step)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900}, route=WEEK.format(w['id']))
    try:
        with holding(page) as held:
            held.hold(EVENTS)
            go(page, w, place)
            press, dialog = button_and_dialog(page, w, step)
            expect(press).to_be_enabled()
            if behind == 'fix list':
                asked = one_step_behind(page)
            else:
                held.hold(PULSE)
                if step == 'Submit':
                    moved = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
                    h.lifecycle(moved, 'validate')
                else:  # reopened, submitted and approved again
                    moved = h.lifecycle(h.lifecycle(h.lifecycle(w, 'reopen')['workspace'], 'submit')['workspace'], 'approve', 'approver')['workspace']
                assert moved['revision'] > w['revision']
            press.click()
            expect(dialog).to_be_visible()
            expect(page.locator('#toast-tray .toast')).to_have_count(0)
            if behind == 'fix list':
                assert asked == [w['revision']] * 2
                expect(dialog).not_to_contain_text('99')
            elif step == 'Submit':
                expect(dialog.locator('.summary-item').filter(has_text='Sessions')).to_contain_text('3')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.parametrize('step,place', [('Submit', 'top bar'), ('Publish', 'top bar'), ('Submit', 'fix list link')])
def test_a_refused_press_keeps_its_reason_on_the_page_until_the_next_press(browser, live_server, h, step, place):
    """A Fix list still behind when read again: no dialog, and why stays where other messages fade (15 s later here). The
    next press takes it away and opens; leaving the rota takes it away too."""
    w = ready(h, step)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900}, route=WEEK.format(w['id']))
    try:
        page.clock.install()
        go(page, w, place)
        press, dialog = button_and_dialog(page, w, step)
        expect(press).to_be_enabled()
        said = page.locator('#toast-tray .toast').filter(has_text=f'The rota changed while it was being checked · press {step} again.')
        asked = one_step_behind(page, 2)
        press.click()
        expect(said).to_be_visible()
        assert page.locator('dialog[open]').count() == 0 and asked == [w['revision']] * 2
        page.clock.fast_forward(15_000)
        expect(said).to_be_visible()
        press.click()
        expect(dialog).to_be_visible()
        expect(said).to_have_count(0)
        page.keyboard.press('Escape')
        expect(dialog).to_have_count(0)
        page.unroute_all(behavior='wait')
        one_step_behind(page, 2)
        press.click()
        expect(said).to_be_visible()
        navigate(page, 'schedule/week/2026-10-04?edit=none')
        expect(said).to_have_count(0)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


@pytest.mark.both_looks
def test_two_tabs_on_two_rotas_each_submit_their_own(browser, live_server, h):
    """Rota A in one tab and rota B in the other: each press opens its own rota's dialog, and none in the other tab."""
    a, b = (h.lifecycle(h.shift(h.workspace(name))['workspace'], 'validate')['workspace'] for name in ('Press rota A', 'Press rota B'))
    context, first = sign_in(browser, live_server, 'coordinator', route=WEEK.format(a['id']))
    try:
        second = context.new_page()
        second.goto(f"{live_server}/#schedule/issues?draft={b['id']}", wait_until='domcontentloaded')
        for page, w, other in ((first, a, second), (second, b, first)):
            press, dialog = button_and_dialog(page, w)
            before = other.locator('dialog[open]').count()
            press.click()
            expect(dialog).to_be_visible()
            expect(page.locator('dialog[open]')).to_have_count(1)
            assert other.locator('dialog[open]').count() == before
    finally:
        context.close()


@pytest.mark.parametrize('chosen', ['Rota’s draft', 'the imported rota'])
def test_a_submit_from_compare_your_rota_ends_in_its_dialog(browser, live_server, h, score_check_on, chosen):
    """Submit on Compare your rota is for the rota chosen there (Rota's own draft at first), with an older Fix list too,
    and while a check of Rota's draft still waits for the worker."""
    source = compared(h)
    # The check its Auto-schedule asked for still waits for a worker (none runs here): it holds nobody up.
    # test_score_check_benchmark has the other states: a check not started in time, and none needed.
    waiting = [job['workspace_id'] for job in h.get('coordinator', '/api/jobs?status=queued')['jobs'] if job['kind'] == 'validation']
    assert len(waiting) == 1 and waiting != [source['id']]
    context, page = sign_in(browser, live_server, 'coordinator', route='schedule/benchmark/compare?draft=' + source['id'])
    try:
        rotas = page.get_by_role('region', name=re.compile('compared with')).get_by_role('radio')
        expect(rotas.last).to_be_checked()
        if chosen == 'the imported rota':
            rotas.first.check()
        w = h.detail(source if chosen == 'the imported rota' else waiting[0])['workspace']
        press, dialog = button_and_dialog(page, w)
        expect(press).to_be_enabled()
        one_step_behind(page)
        press.click()
        expect(dialog).to_be_visible()
        dialog.get_by_role('button', name='Submit for review', exact=True).click()
        expect(page.locator('#toast-tray').get_by_text('Submitted for review', exact=True)).to_be_visible()
        status = {ident: h.detail(ident)['workspace']['status'] for ident in (source['id'], waiting[0])}
        assert status == {source['id']: 'draft', waiting[0]: 'draft', w['id']: 'submitted'}
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_submit_confirms_the_save_and_names_possible_reviewers_for_a_short_step(browser, live_server, h):
    from .governance_support import identity, route

    identity(h, 'available_reviewer', ['staff'])
    route(h, [{'key': 'programme', 'label': 'Programme review', 'role': 'programme_lead', 'approvals_required': 2}])
    w = h.lifecycle(h.shift(h.workspace())['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', route=WEEK.format(w['id']))
    try:
        page.get_by_role('button', name='Submit for review…', exact=True).click()
        dialog = page.get_by_role('dialog', name=f"Submit {w['name']} for review")
        dialog.get_by_role('button', name='Submit for review', exact=True).click()
        warning = page.locator('#toast-tray .toast.warning').filter(has_text='Submitted for review')
        expect(warning).to_contain_text('Too few people can complete the next approval step (Programme review)')
        expect(warning).to_contain_text('Programme lead role')
        expect(warning).to_contain_text('Fictional available_reviewer')
        assert h.detail(w)['workspace']['status'] == 'submitted'
        warning.get_by_role('button', name='Dismiss message').click()
        expect(warning).to_have_count(0)
    finally:
        context.close()
