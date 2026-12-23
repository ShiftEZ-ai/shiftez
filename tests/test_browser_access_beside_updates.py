"""A lost role is drawn at once beside everything else that decides when a page is read or a step may be pressed: a
colleague's change, an own save that moved the inputs, a linked session about to open, and each reason that holds Submit.
Every order is forced."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, reads_settled, wait_held  # noqa: F401
from .test_browser_access_pages import SAVES, Reader
from .test_browser_others_changes import SEND
from .test_browser_published_currency import RELOADED, at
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

    save = hold_save(page, 'workspace.undo', undo)
    reader.lose('coordinator')
    without(page, 'Coordinator')
    expect(page.locator('.rota-decisions [data-rota-step]')).to_have_count(0)
    save.continue_()
    expect(page.locator('.toast').filter(has_text='The change you were saving was not saved.')).to_have_count(1)


@pytest.mark.parametrize('heard', ['waiting', 'being read'])
def test_a_lost_role_beside_a_colleagues_change(browser, live_server, h, heard):
    """`waiting`: the change is kept while someone types; the draw for the roles left shows it. `being read`: the account
    was answered before the role went, and lands after the draw: it never comes back."""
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
    page.route('**/api/me', lambda route: route.continue_() if late else late.append((route, route.fetch())))
    reader.admin.command('catalogue.create', {'catalogue': 'tags', 'value': {'name': 'Synthetic team', 'labels': ['people']}, 'reason': 'Synthetic configuration'})
    wait_held(page, late)
    route, old = late[0]
    assert 'approver' in old.json()['roles']
    reader.lose('approver')
    without(page, 'Approver')
    with page.expect_response('**/api/me'):
        route.fulfill(response=old)
    reads_settled(page)
    without(page, 'Approver')


@pytest.mark.parametrize('role', ['approver', 'coordinator'])
def test_a_lost_role_beside_an_own_save_that_moved_the_inputs(browser, live_server, h, role):
    """The server has saved it, and says so only once the page is drawn for the roles left: that reply brings nothing back."""
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', 'approver', 'auditor')
    page = reader.page
    draft(h, page)
    save = own_leave(page, h)
    reply = save.fetch()
    assert reply.ok and reply.json()['inputs_moved'] is True, reply.text()
    reader.lose(role)
    without(page, role.capitalize())
    save.fulfill(response=reply)
    expect(page.locator('.toast').filter(has_text='The change you were saving was saved.')).to_have_count(1)
    reads_settled(page, [save])  # a page started again never reads that reply's body
    without(page, role.capitalize())
    expect(page.locator('.rota-decisions [data-rota-step]')).to_have_count(1 if role == 'approver' else 0)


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
