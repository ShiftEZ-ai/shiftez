"""A lost role is drawn at once beside everything else that decides when a page is read or a step may be pressed: a
colleague's change, an own save that moved the inputs, a linked session about to open, and each reason that holds Submit.
Every order is forced."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, holding, live_server, navigate, reads_settled, route_fetch, wait_held  # noqa: F401
from .test_browser_access_pages import KEEP_MESSAGES, REFUSED, SAVES, Reader, keep_messages
from .test_browser_others_changes import PULSES, SEND
from .test_browser_published_changes import published
from .test_browser_published_currency import RELOADED, at, duty
from .test_browser_schedule import show
from .test_browser_session_address import FRAMES

pytestmark = pytest.mark.browser
HOLDS = ['unconfirmed', 'saving', 'checking', 'manual-check', 'whole-loading', 'redraw', 'press']  # dom.ts STEP_HOLD_PRIORITY
HOLD_STEP = """async reasons => {const {addStepHold} = await import(document.querySelector('script[type=module]').src.replace(/app\\.js.*$/, 'dom.js'));
    for (const reason of reasons) addStepHold(document.querySelector('.rota-decisions [data-rota-step]'), reason, {why: 'Waits: ' + reason, shown: true});}"""


def draft(h, page):
    w = h.shift(h.workspace('Draft rota'), at(6), at(6, 12), people=[h.seed['people'][0]])['workspace']
    navigate(page, f"schedule/week/2026-10-06?edit={w['id']}")
    expect(page.locator('.rota-decisions [data-rota-step]')).to_be_visible()
    reads_settled(page)
    return w


def without(page, role):
    """Drawn for the roles left, and usable."""
    expect(page.get_by_role('button', name=re.compile(f'^Account menu, .*{role}'))).to_have_count(0, timeout=RELOADED)
    expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule', timeout=RELOADED)
    expect(page.locator('#main [inert], .topbar [inert]')).to_have_count(0)


def hold_save(page, kind, act):
    """The page's own save of this kind, held before the server has it."""
    held = []
    page.route(SAVES, lambda route: held.append(route) if route.request.post_data_json['kind'] == kind else route.continue_())
    act()
    wait_held(page, held)
    return held[0]


def own_leave(page, h):
    """Someone's leave: it moves the inputs."""
    return hold_save(page, 'availability.record', lambda: page.evaluate(SEND.replace('async args => (await', 'args => void (async () => (await').replace('(...args)', '(...args))().catch(() => {})'),
                  ['availability.record', {'person_id': h.seed['people'][0], 'kind': 'recorded_leave', 'private_reason': 'Synthetic',
                                           'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-05T00:00:00+02:00'}]))


def test_no_reason_that_holds_submit_holds_a_lost_role(browser, live_server, h):
    """All of them at once, and a save of the person's own unanswered throughout."""
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', 'approver', 'auditor')
    page = reader.page
    draft(h, page)
    submit, save = page.locator('.rota-decisions [data-rota-step]'), own_leave(page, h)
    page.evaluate(HOLD_STEP, HOLDS)
    assert set(submit.get_attribute('data-step-holds').split(',')) >= set(HOLDS)
    reader.lose('approver')
    without(page, 'Approver')
    expect(submit).to_be_visible()  # still theirs, with only the reasons that are true now
    expect(submit).not_to_have_attribute('data-step-holds', re.compile('manual-check|redraw|press'))
    page.evaluate(HOLD_STEP, HOLDS)
    reader.lose('coordinator')
    without(page, 'Coordinator')
    expect(submit).to_have_count(0)
    expect(page.get_by_role('button', name=re.compile('^Add session'))).to_have_count(0)
    save.abort()


def test_an_undo_of_the_draft_under_way_never_holds_a_lost_role(browser, live_server, h):
    """The page starts again, so the reply itself is dropped; how the save ended is still said, once."""
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', 'auditor')
    page = reader.page
    draft(h, page)

    def undo():
        page.locator('.planner-bar').get_by_role('button', name=re.compile('^Undo')).first.click()
        page.get_by_role('button', name=re.compile('^Confirm Undo')).click()  # somebody else's edit is asked for twice

    keep_messages(page)
    save = hold_save(page, 'workspace.undo', undo)
    reader.lose('coordinator')
    without(page, 'Coordinator')
    expect(page.locator('.rota-decisions [data-rota-step]')).to_have_count(0)
    save.continue_()
    expect(page.locator('.toast').filter(has_text='The change you were saving was not saved.')).to_have_count(1)


@pytest.mark.parametrize('heard', ['waiting', 'being read', 'refused'])
def test_a_lost_role_beside_a_colleagues_change(browser, live_server, h, heard):
    """`waiting`: the change is kept while someone types; the draw for the roles left shows it. `being read`: the account
    was answered before the role went, and lands after the draw: it never comes back. `refused`: the lists are refused after
    it: a refusal for the old account is not shown on the new page."""
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', 'approver')
    page = reader.page
    draft(h, page)
    if heard == 'waiting':
        page.evaluate("document.querySelector('#main').prepend(Object.assign(document.createElement('input'), {id: 'typing'}))")
        page.locator('#typing').focus()
        with page.expect_event('console', predicate=lambda c: c.text == 'heard'):
            page.evaluate("addEventListener('live-changes', () => console.log('heard'), {once: true})")
            reader.admin.command('workspace.create', {'name': 'Colleague rota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'base_publication_id': None})
        expect(page.locator('.app-footer')).not_to_contain_text('other draft')
        reader.lose('approver')
        without(page, 'Approver')
        expect(page.locator('.app-footer')).to_contain_text('1 other draft')
        return
    late = []
    page.route('**/api/me' if heard == 'being read' else '**/api/catalogues?*',
               lambda route: route.continue_() if late else late.append((route, route_fetch(route))))
    reader.admin.command('catalogue.create', {'catalogue': 'tags', 'value': {'name': 'Synthetic team', 'labels': ['people']}, 'reason': 'Synthetic configuration'})
    wait_held(page, late)
    route, old = late[0]
    assert heard == 'refused' or 'approver' in old.json()['roles']
    reader.lose('approver')
    without(page, 'Approver')
    with page.expect_response(route.request.url):
        if heard == 'refused':
            route.fulfill(status=403, json={'error': {'code': 'FORBIDDEN', 'message': 'Refused for the old account'}})
        else:
            route.fulfill(response=old)
    reads_settled(page)
    without(page, 'Approver')
    expect(page.get_by_text('Refused for the old account')).to_have_count(0)
    expect(page.locator('.stale-banner')).to_have_count(0)
    expect(page.locator('#connection')).to_have_attribute('aria-label', 'Connected')


@pytest.mark.parametrize('role', ['approver', 'coordinator'])
def test_a_lost_role_beside_an_own_save_that_moved_the_inputs(browser, live_server, h, role):
    """The server has saved it, and says so only once the page is drawn for the roles left: that reply brings nothing back."""
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', 'approver', 'auditor')
    page = reader.page
    draft(h, page)
    keep_messages(page)
    save = own_leave(page, h)
    reply = route_fetch(save)
    assert reply.ok and reply.json()['inputs_moved'] is True, reply.text()
    reader.lose(role)
    without(page, role.capitalize())
    save.fulfill(response=reply)
    expect(page.locator('.toast').filter(has_text='The change you were saving was saved.')).to_have_count(1)
    reads_settled(page, [save])  # a page started again never reads that reply's body
    without(page, role.capitalize())
    expect(page.locator('.rota-decisions [data-rota-step]')).to_have_count(1 if role == 'approver' else 0)


def test_an_unconfirmed_save_is_still_said_and_checked_after_a_lost_role(browser, live_server, h):
    """"Check the rota" is pressed, the role goes, and the rota is answered after the page was drawn again. That answer is
    no reading of the new page: it still says the save is unconfirmed and offers the check, which then works."""
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', 'approver')
    page = reader.page
    w = draft(h, page)
    page.evaluate("""async id => {const {beginSaveHold} = await import(document.querySelector('script[type=module]').src.replace(/app\\.js.*$/, 'api.js'));
        beginSaveHold('shift.update', [id]).unconfirm();}""", w['id'])
    check = page.locator('.planner-bar .check-rota-btn')
    expect(check).to_be_visible()
    old, asked = [], []  # every read of the rota asked for before the role goes waits; later ones pass
    page.route(re.compile(f"/api/workspaces/{w['id']}\\?view=schedule"), lambda route: route.continue_() if old else asked.append(route))
    check.click()
    wait_held(page, asked)
    reads_settled(page, asked)
    old.extend(asked)
    reader.lose('approver')
    without(page, 'Approver')
    for route in old:
        route.continue_()
    reads_settled(page)
    expect(check).to_be_visible()
    expect(page.locator('#save-state')).to_contain_text('Couldn’t confirm')
    check.click()
    expect(check).to_have_count(0)
    expect(page.locator('#save-state')).not_to_contain_text('Couldn’t confirm')


@pytest.mark.parametrize('role', ['approver', 'coordinator'])
def test_a_lost_role_before_a_linked_session_opens(browser, live_server, h, role):
    """The rota is drawn and its session is about to open. The draw for the roles left opens it, with only their actions."""
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', 'approver', 'auditor')
    page = reader.page
    w = h.shift(h.workspace('Draft rota'), at(6), at(6, 12), people=[h.seed['people'][0]])['workspace']
    shift = h.detail(w)['shifts'][0]['id']
    reader.context.add_init_script(FRAMES)
    page.reload()
    expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'home', timeout=RELOADED)
    reads_settled(page)
    page.evaluate('() => {frames_.hold = true}')
    page.evaluate('route => {location.hash = route}', f"schedule/week/2026-10-06?edit={w['id']}&shift={shift}&panel=session")
    expect(page.locator('#main[data-loaded-view=schedule] .planner-main .wk')).to_be_visible()
    reader.lose(role)
    expect(page.get_by_role('button', name=re.compile(f'^Account menu, .*{role.capitalize()}'))).to_have_count(0, timeout=RELOADED)
    page.evaluate('() => frames_.release()')
    without(page, role.capitalize())
    expect(page.locator('.wk-panel, .dock-panel').first).to_contain_text('Staff 01')
    expect(page.locator('.wk-panel, .dock-panel').get_by_role('button', name=re.compile('^(Edit session|Save|Add a person|Remove)'))).to_have_count(0) \
        if role == 'coordinator' else expect(page.locator('.wk-panel')).to_be_visible()
    expect(page).to_have_url(re.compile('shift=' + shift))


# The server has answered the change (`gate.answers`); the page gets that answer when the test says so.
GATE = """(() => {const send = window.fetch, gate = window.gate = {answers: []}, open = new Promise(done => {gate.go = done;});
    window.fetch = async (url, o) => {const reply = await send(url, o);
        if (String(url).endsWith('/api/commands') && String(o?.body).includes('"publication.change"')) {gate.answers.push(reply.status); await open;}
        return reply;};})()"""
ME, POLL = '**/api/me', '**/api/pulse*'


# Every order with both pages and both ends. The words for each end and count: test_client_rota_visit.py.
@pytest.mark.parametrize('ends,kept,order', [
    (200, 'auditor', 'before the redraw'), (403, 'nothing', 'before the redraw'), (200, 'auditor', 'while it reads'), (403, 'nothing', 'while it reads'),
    (403, 'auditor', 'after it stands'), (200, 'nothing', 'after it stands'), (200, 'auditor', 'in the same moment'), (403, 'nothing', 'in the same moment')])
def test_how_a_save_ended_is_said_once_in_every_order(browser, live_server, h, ends, kept, order):
    """An own save meets the withdrawal. `auditor`: the page stays and is drawn again, with the save's own message.
    `nothing`: the app starts again, and says how the save ended once the new page stands."""
    day = published(h)[0].isoformat()
    reader = Reader(browser, live_server, h, *['staff', 'coordinator'] + (['auditor'] if kept == 'auditor' else []))
    page = reader.page
    for script in (PULSES, GATE, KEEP_MESSAGES):
        reader.context.add_init_script(script)
    page.reload()
    page.wait_for_function('() => window.live.seen.length > 0')
    show(page, f'schedule/week/{day}?edit=none')
    expect(duty(page, h, 0)).to_have_count(1)
    reads_settled(page)

    saves = []
    page.on('request', lambda r: saves.append(r) if r.url.endswith('/api/commands') and r.post_data_json['kind'] == 'publication.change' else None)

    def withdraw():
        """The server has taken the role; the page has not heard of it."""
        page.evaluate('() => {live.held = true}')
        reader.lose('coordinator')
        page.wait_for_function("() => live.waiting.some(d => !JSON.parse(d).roles.includes('coordinator'))", timeout=RELOADED)

    def save():
        duty(page, h, 0).click()
        page.locator('.dock-panel').get_by_role('button', name=re.compile('^Change .* on this session$')).first.click()
        page.get_by_role('menuitem', name=re.compile('^Mark absent')).first.click()
        page.wait_for_function('() => gate.answers.length === 1', timeout=RELOADED)
        assert page.evaluate('gate.answers') == [ends]

    own = 'marked absent' if ends == 200 else REFUSED
    outcome = own if kept == 'auditor' else f"The change you were saving was {'' if ends == 200 else 'not '}saved."
    said = page.locator('.toast').filter(has_text=re.compile(f'{re.escape(own)}|The change you were saving|not known whether'))
    with holding(page) as held:
        held.hold(POLL)  # the page's own check would tell it too early
        for step in (save, withdraw) if ends == 200 else (withdraw, save):
            step()
        if order == 'before the redraw':
            page.evaluate('() => gate.go()')
            expect(said).to_contain_text(own)
        if order == 'while it reads':
            held.hold(ME)
        held.release(POLL)
        page.evaluate('() => {%s live.release();}' % ('gate.go();' if order == 'in the same moment' else ''))
        if order == 'while it reads':
            wait_held(page, held[ME])
            page.evaluate('() => gate.go()')
            if kept == 'auditor':
                expect(said).to_contain_text(own)
            held.release(ME)
        without(page, 'Coordinator')
        if order == 'after it stands':
            expect(said).to_have_count(0)
            page.evaluate('() => gate.go()')
    expect(said).to_have_count(1)
    expect(said).to_contain_text(outcome)
    reads_settled(page, saves)  # a page started again never reads that reply's body
    without(page, 'Coordinator')
    expect(said).to_have_count(1)
    expect(said.locator('.toast-action').filter(has_text='Undo')).to_have_count(0)  # no longer theirs to do


@pytest.mark.both_looks
def test_a_message_waiting_for_its_page_gives_up_its_undo_with_the_role(browser, live_server, h):
    """The save is answered while the page is being read again, so its message waits for that page (#5136); the coordinator
    role goes meanwhile. The message is still said, once, without the Undo that is no longer theirs."""
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', 'auditor')
    page = reader.page
    w = h.workspace('Draft rota')
    navigate(page, 'schedule/week/2026-10-06?edit=none')
    keep_messages(page)
    reads_settled(page)
    lists = []
    page.route('**/api/workspaces?*', lambda route: route.continue_() if lists else lists.append(route))
    reader.admin.command('workspace.create', {'name': 'Colleague rota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'base_publication_id': None})
    wait_held(page, lists)
    page.evaluate(SEND, ['shift.create', {'workspace_id': w['id'], 'assignment_type_id': h.seed['type'], 'location_id': h.seed['locations'][0],
                         'service_ids': [h.seed['services'][0]], 'start': at(6), 'end': at(6, 12), 'participants': [],
                         'attributes': {}, 'override_reason': 'Synthetic change'}, None, w['revision']])
    said = page.locator('.toast').filter(has_text='Session added')
    expect(said.filter(visible=True)).to_have_count(0)
    reader.lose('coordinator')
    without(page, 'Coordinator')
    lists[0].continue_()
    expect(said).to_be_visible()
    expect(said.locator('.toast-action')).to_have_count(0)


@pytest.mark.both_looks
@pytest.mark.parametrize('kept', ['nothing', 'auditor'])
def test_a_change_waiting_behind_another_is_said_after_a_lost_role(browser, live_server, h, kept):
    """Two changes to one rota: the first is saved but not answered, the second waits for it. `nothing`: the app starts
    again, the second is never sent, and one sentence says how both ended. `auditor`: the page stays, the second is
    sent then and refused for the role that is gone, and both are answered."""
    reader = Reader(browser, live_server, h, *['staff', 'coordinator'] + (['auditor'] if kept == 'auditor' else []))
    page = reader.page
    w = h.workspace('Draft rota')
    navigate(page, 'schedule/week/2026-10-06?edit=none')
    keep_messages(page)
    reads_settled(page)
    asked = []
    page.route(SAVES, lambda route: asked.append(route))
    create = ['shift.create', {'workspace_id': w['id'], 'assignment_type_id': h.seed['type'], 'location_id': h.seed['locations'][0],
                               'service_ids': [h.seed['services'][0]], 'start': at(6), 'end': at(6, 12), 'participants': [],
                               'attributes': {}, 'override_reason': 'Synthetic change'}, None, w['revision']]
    twice = SEND.replace('async args => (await', 'args => void (async () => {const send = (await').replace('command(...args)', "command;"
                         " send(...args).catch(() => {}); send(...args).catch(() => {});})()")
    page.evaluate(twice, create)
    wait_held(page, asked)
    reply = route_fetch(asked[0])
    assert reply.ok, reply.text()
    reader.lose('coordinator')
    without(page, 'Coordinator')
    assert len(asked) == 1
    toasts = page.locator('.toast')
    if kept == 'nothing':
        expect(toasts.filter(has_text='The change you were saving was not sent, so it was not saved.')).to_have_count(1)
    asked[0].fulfill(response=reply)
    if kept == 'nothing':
        expect(toasts.filter(has_text='One change was saved, one was not sent.')).to_have_count(1)
        expect(toasts.filter(has_text='The change you were saving')).to_have_count(0)
        reads_settled(page, asked)
        assert len(asked) == 1  # never sent afterwards
    else:
        wait_held(page, asked, count=2)
        asked[1].continue_()
        said = toasts.filter(has_text='Session added')  # the first one's own message, without the Undo that is no longer theirs
        expect(said).to_have_count(1)
        expect(said.locator('.toast-action')).to_have_count(0)
        expect(toasts.filter(has_text=REFUSED)).to_have_count(1)
    assert len(h.detail(w)['shifts']) == 1
