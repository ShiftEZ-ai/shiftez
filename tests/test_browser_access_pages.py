"""Every page follows its reader's access: what a role or a department showed goes with it, and only that."""
import re
from datetime import date

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from apps.worker.main import process_one

from .browser_seed import seeded
from .governance_support import identity, second_department
from .test_browser import TEST_PASSWORD, browser, draft_chip, holding, live_server, navigate, planner_tool, reads_settled, sign_in, wait_held, wait_until  # noqa: F401
from .test_browser_be18_check import unserved_check
from .test_browser_requests import new_request
from .test_browser_published_currency import RELOADED, WIDE, Other, at, duty, open_export, rota, week  # noqa: F401

pytestmark = pytest.mark.browser


def binding(h, who, role):
    return next(b for b in h.get('admin', '/api/access')['bindings'] if b['identity_id'] == who and b['role'] == role)


@seeded
def access_scenario(h, roles):
    """Build each repeated rota and reader-role combination once per worker."""
    rota(h)
    return identity(h, 'changing-reader', list(roles), person=h.seed['people'][1])


class Reader:
    """Someone with `roles`, on their own page; `lose` takes roles away through another session on the live server."""
    def __init__(self, browser, origin, h, *roles, seeded_setup: bool = False, route=None, init_scripts=()):
        roles = tuple(roles)
        self.who = access_scenario(h, roles) if seeded_setup else identity(h, 'changing-reader', list(roles), person=h.seed['people'][1])
        self.h = h
        self.held = {role: binding(h, self.who, role) for role in roles}
        self.admin = Other(browser, origin, 'admin')
        self.context, self.page = sign_in(browser, origin, 'changing-reader', viewport=WIDE, route=route, init_scripts=init_scripts)

    def lose(self, *roles):
        for role in roles:
            b = self.held[role]
            self.admin.command('role.revoke', {'reason': 'Cover ended'}, b['id'], b['revision'])


def hold(page):
    """Keeps the page busy (an open menu), so an ordinary live update would wait."""
    page.evaluate("document.querySelector('#main').firstElementChild.dataset.before = ''")
    page.get_by_role('button', name=re.compile('^Account menu, ')).click()
    expect(page.locator('.popover')).to_be_visible()


# Three pages with team content, and a role whose loss takes them away. Every page and tab: test_client_rota_visit.py.
PAGES = {'home': 'coordinator', 'people': 'coordinator', 'configuration': 'coordinator'}


@pytest.mark.parametrize('address', PAGES)
def test_a_page_goes_with_the_role_that_showed_it(browser, live_server, h, address):
    reader = Reader(browser, live_server, h, 'staff', PAGES[address], seeded_setup=True, route=address)
    hold(reader.page)
    reader.lose(PAGES[address])
    expect(reader.page.locator('[data-before], .popover')).to_have_count(0)
    expect(reader.page.get_by_role('status').filter(has_text='Your access changed.')).to_be_visible(timeout=RELOADED)


def test_a_focused_search_never_keeps_the_people_list(browser, live_server, h):
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', seeded_setup=True, route='people')
    page = reader.page
    page.locator('#main input[type=search]').first.fill('Staff')
    page.evaluate("document.querySelector('#main').firstElementChild.dataset.before = ''")
    reader.lose('coordinator')
    expect(page.locator('[data-before]')).to_have_count(0)


@pytest.mark.parametrize('open_', ['duty', 'export', 'form'])
def test_a_role_that_still_reads_the_rota_keeps_it(browser, live_server, h, open_):
    """Coordinator to auditor: the published rota, its panel and its export stay; what only a coordinator edits closes."""
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', 'auditor', seeded_setup=True, route='schedule/week/2026-10-06?edit=none')
    page = reader.page
    week(page, h)
    page.evaluate("""chip => {window.emptied = 0; new MutationObserver(() => {
        if (!document.querySelector('#main ' + chip)) window.emptied++;})
        .observe(document.body, {childList: true, subtree: true});}""", draft_chip(h.seed['people'][0]))
    if open_ == 'duty':
        duty(page, h, 0).click()
    elif open_ == 'export':
        dialog = open_export(page)
        # A message loses its action in the same step that decides what stays open (app.ts drawForRoles).
        page.evaluate("""() => {const tray = document.querySelector('#toast-tray') || document.body.appendChild(Object.assign(document.createElement('div'), {id: 'toast-tray'}));
            tray.append(Object.assign(document.createElement('div'), {className: 'toast with-action', id: 'offer'}));}""")
        expect(page.locator('#offer')).to_have_count(1)
    else:
        page.get_by_role('button', name='New rota', exact=True).click()
        expect(page.locator('dialog[open] form')).to_be_visible()
    reader.lose('coordinator')
    if open_ == 'export':
        expect(page.locator('#offer')).not_to_have_class(re.compile('with-action'))
        expect(dialog).to_be_visible()
    else:
        expect(page.locator('dialog[open]')).to_have_count(0)
    expect(page.locator('.topbar').get_by_text('New rota', exact=True)).to_have_count(0, timeout=RELOADED)
    if open_ == 'export':  # the page was drawn again under it, and it still gives its file
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Image (PNG)', exact=True).click()
        with page.expect_download(timeout=RELOADED) as download:
            dialog.get_by_role('button', name='Save PNG', exact=True).click()
        assert download.value.suggested_filename.endswith('.png')
        page.keyboard.press('Escape')
        expect(page.locator('dialog[open]')).to_have_count(0)
    expect(duty(page, h, 0)).to_have_count(1)
    expect(page.locator('#main [inert]')).to_have_count(0)
    if open_ == 'duty':
        expect(page.locator('.dock-panel')).to_contain_text('Staff 01')
        expect(page.locator('.dock-panel').get_by_role('button', name='Add a person', exact=True)).to_have_count(0)
    assert page.evaluate('window.emptied') == 0


SAVES = '**/api/commands'
KEEP_MESSAGES = "(() => {const wait = window.setTimeout; window.setTimeout = (f, ms, ...a) => wait(f, ms >= 7000 && ms <= 14000 ? 2 ** 30 : ms, ...a);})()"
REFUSED = 'Your current role does not permit this action'


def keep_messages(page):
    """Messages never run out of time, however slow the machine: one that is missing was lost."""
    page.evaluate(KEEP_MESSAGES)


@pytest.mark.parametrize('busy', ['save refused', 'form saving', 'typing'])
def test_a_lost_role_is_drawn_before_anything_under_way_ends(browser, live_server, h, busy):
    """Nothing holds the draw for the roles left: not the person's own save (unanswered here until the page is drawn), nor
    someone typing. The save's answer is said once, afterwards."""
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', 'auditor', seeded_setup=True, route='schedule/week/2026-10-06?edit=none')
    page = reader.page
    week(page, h)
    keep_messages(page)
    reads_settled(page)
    new_rota = page.get_by_role('button', name='New rota', exact=True)
    with holding(page) as held:
        if busy == 'typing':
            page.evaluate("document.querySelector('#main').prepend(Object.assign(document.createElement('input'), {id: 'typing'}))")
            page.locator('#typing').press_sequentially('My own words')
        elif busy == 'form saving':
            new_rota.click()
            form = page.locator('dialog[open] form')
            name = form.get_by_role('textbox', name=re.compile('name', re.I)).first
            expect(name).not_to_have_value('')  # suggested from the dates; only words typed into an empty field are given back
            name.fill('')
            name.press_sequentially('Winter rota')
            held.hold(SAVES)
            form.locator('button[type=submit]').click()
            wait_held(page, held[SAVES])
        else:
            duty(page, h, 0).click()
            page.locator('.dock-panel').get_by_role('button', name=re.compile('^Change .* on this session$')).click()
            held.hold(SAVES)
            page.get_by_role('menuitem', name=re.compile('^Mark absent')).first.click()
            wait_held(page, held[SAVES])
        reader.lose('coordinator')
        # Drawn for the roles left, and usable, while the save is still unanswered.
        expect(page.locator('.topbar').get_by_text('New rota', exact=True)).to_have_count(0, timeout=RELOADED)
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule', timeout=RELOADED)
        expect(page.locator('#main [inert], .topbar [inert]')).to_have_count(0)
        expect(duty(page, h, 0)).to_have_count(1)
        if busy == 'typing':
            given = page.get_by_role('dialog', name='What you typed', exact=True)
            expect(given.get_by_role('textbox')).to_have_value('My own words')
            return
        assert len(held[SAVES]) == 1
        held.release(SAVES)
    said = page.locator('.toast').filter(has_text=REFUSED)
    expect(said).to_have_count(1)
    expect(new_rota).to_have_count(0)
    expect(page.locator('.dock-panel, dialog[open]:not([data-typed])')).to_have_count(0)
    if busy == 'form saving':
        expect(page.get_by_role('dialog', name='What you typed', exact=True).get_by_role('textbox')).to_have_value('Winter rota')


def test_a_lost_role_is_drawn_under_an_open_menu(browser, live_server, h):
    """A coordinator who also approved: no page or window needs the approver role alone, and still nothing waits."""
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', 'approver', seeded_setup=True, route='schedule/week/2026-10-06?edit=none')
    page = reader.page
    week(page, h)
    reads_settled(page)
    hold(page)
    reader.lose('approver')
    expect(page.get_by_role('button', name=re.compile('^Account menu, .*Approver'))).to_have_count(0, timeout=RELOADED)
    expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule', timeout=RELOADED)
    expect(page.locator('[data-before], .popover, #main [inert]')).to_have_count(0)
    expect(page.get_by_role('button', name='New rota', exact=True)).to_be_visible()


SESSIONS = '**/api/schedule/sessions?*'  # what every draw of the week waits for


@pytest.mark.parametrize('order', ['redraw first', 'redraw second', 'read fails'])
def test_the_page_kept_for_new_roles_can_be_used_again(browser, live_server, h, order):
    """While the page is drawn for the new roles the old one stays, not to be used. A quiet redraw of the page's own meets
    that draw, before or after it, and the reader has opened the account menu: the page never stays unusable."""
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', 'auditor', seeded_setup=True, route='schedule/week/2026-10-06?edit=none')
    page = reader.page
    week(page, h)
    reads_settled(page)

    def redraw():
        page.evaluate("dispatchEvent(new CustomEvent('rota-saved', {detail: {replayed: true}}))")

    with holding(page) as held:
        held.hold(SESSIONS)
        if order == 'redraw first':
            redraw()
            wait_held(page, held[SESSIONS])
        reader.lose('coordinator')
        expect(page.locator('#main > [inert], #main > div > [inert]')).to_have_count(1, timeout=RELOADED)
        wait_held(page, held[SESSIONS], count=2 if order == 'redraw first' else 1)
        if order == 'redraw second':
            redraw()
            wait_held(page, held[SESSIONS], count=2)
        if order == 'read fails':
            # Every one until the page says so: one that failed before the page needed it is asked for again.
            page.route(SESSIONS, lambda route: route.abort())
            for route in held.routes.pop(SESSIONS):
                route.abort()
        else:
            page.get_by_role('button', name=re.compile('^Account menu, ')).click()
            expect(page.locator('.popover')).to_be_visible()
            held.release(SESSIONS)
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule', timeout=RELOADED)
        expect(page.locator('#main [inert], #main [data-earlier]')).to_have_count(0)
    if order == 'read fails':
        retry = page.locator('#main').get_by_role('button', name='Retry', exact=True)
        expect(retry).to_be_visible()
        page.unroute(SESSIONS)
        retry.click()
    else:
        page.keyboard.press('Escape')
    duty(page, h, 0).click(timeout=RELOADED)
    expect(page.locator('.dock-panel')).to_contain_text('Staff 01')


@pytest.mark.parametrize('kept', ['staff', 'auditor'])
def test_a_draft_closes_with_the_role_that_edits_it(browser, live_server, h, kept):
    """Staff read no draft; an auditor still reads it, without anything to edit it with."""
    w = h.shift(h.workspace('Draft rota'), at(6), at(6, 12), people=[h.seed['people'][0]])['workspace']
    reader = Reader(browser, live_server, h, kept, 'coordinator', route=f"schedule/week/2026-10-06?edit={w['id']}")
    page, chip, add = reader.page, draft_chip(h.seed['people'][0]), re.compile('^Add session')
    expect(page.locator(chip).first).to_be_visible()
    expect(page.get_by_role('button', name=add).first).to_be_visible()
    hold(page)
    reader.lose('coordinator')
    expect(page.locator('[data-before], .popover')).to_have_count(0)
    expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule', timeout=RELOADED)
    expect(page.locator(chip)).to_have_count(1 if kept == 'auditor' else 0)
    expect(page.get_by_role('button', name=add)).to_have_count(0)
    assert (w['id'] in page.url) == (kept == 'auditor')


def add_role(h, who, department):
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=who, department_id=department, role='coordinator', starts_on=date(2020, 1, 1)))


def sign_in_elsewhere(reader, origin, department):
    reply = reader.context.request.post(origin + '/auth/login', headers={'origin': origin},
                                        data={'username': 'changing-reader', 'password': TEST_PASSWORD, 'department_id': department})
    assert reply.ok, reply.text()


EVENTS, PULSE = re.compile(r'/api/events(\?|$)'), '**/api/pulse'


def without_stream(page):
    """The live stream drops and is refused until its route goes; it tries again by itself. No pulse of this sign-in is
    answered: only the stream can tell of another."""
    refused, session = [], lambda route: route.request.headers.get('x-session-id')
    asked = []
    page.route(PULSE, lambda route: asked.append(route) if not asked or session(route) == session(asked[0]) else route.continue_())
    page.route(EVENTS, lambda route: (refused.append(route.request), route.fulfill(status=503, body='')))
    page.evaluate("dispatchEvent(new Event('offline')); dispatchEvent(new Event('online'))")
    wait_until(page, lambda: refused, 'the page never asked for its live stream again')


def started_elsewhere(page, h):
    expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'home', timeout=RELOADED)
    expect(page.locator('dialog[open], .dock-panel')).to_have_count(0)
    expect(page.get_by_role('status').filter(has_text='a different account or department')).to_be_visible()
    assert h.seed['people'][0] not in page.content()
    navigate(page, 'schedule/week/2026-10-06?edit=none')
    expect(duty(page, h, 0)).to_have_count(0)


@pytest.mark.parametrize('open_', ['duty', 'form'])
def test_another_department_starts_the_page_again(browser, live_server, h, open_):
    """The same browser signs in to another department in a second tab: the first tab's live stream then answers for that
    department, and everything of the first one goes before anything of the second is drawn."""
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', seeded_setup=True, route='schedule/week/2026-10-06?edit=none')
    other = second_department(h)
    add_role(h, reader.who, other)
    page = reader.page
    week(page, h)
    if open_ == 'duty':
        duty(page, h, 0).click()
    else:
        page.get_by_role('button', name='New rota', exact=True).click()
    reads_settled(page)  # a read sent with the last sign-in would be refused first (the next test)
    # The stream really drops: a hand-fired job-subscriptions-changed connects it again only when a new job is followed.
    without_stream(page)
    sign_in_elsewhere(reader, live_server, other)
    page.unroute(EVENTS)  # the stream connects again
    started_elsewhere(page, h)


@pytest.mark.parametrize('job', ['followed', 'ended'])
@pytest.mark.parametrize('change', ['role', 'department'])
def test_a_page_that_followed_a_check_still_learns_of_an_access_change(browser, live_server, h, change, job):
    """Its stream stays open when the check ends, and still belongs to this sign-in: a role lost there, or the sign-in
    replaced by one to another department, reaches the page while it follows the check and right after."""
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', seeded_setup=True)
    other = second_department(h)
    add_role(h, reader.who, other)
    w, check = unserved_check(h)  # last: a check that waited for minutes is no longer followed
    page, streams = reader.page, []
    page.on('request', lambda r: streams.append(r.url) if EVENTS.search(r.url) else None)
    navigate(page, 'schedule/week/2026-10-04?edit=' + w['id'])
    wait_until(page, lambda: any(check['id'] in url for url in streams), 'the page never followed the check')
    if job == 'ended':
        assert process_one(h.app.state.engine)
        expect(page.locator('.app-footer [data-check-line]')).to_have_count(0)
    reads_settled(page)
    if change == 'role':
        add = page.get_by_role('button', name=re.compile('^Add session')).first
        expect(add).to_be_visible()
        reader.lose('coordinator')
        expect(add).to_have_count(0, timeout=RELOADED)
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule', timeout=RELOADED)
        assert w['id'] not in page.url
    else:
        sign_in_elsewhere(reader, live_server, other)
        expect(page.locator('dialog.login-resume')).to_be_visible(timeout=RELOADED)  # nothing of it can be used
        page.evaluate("dispatchEvent(new Event('focus'))")
        started_elsewhere(page, h)


def test_a_form_of_other_people_gives_back_only_the_typed_words(browser, live_server, h):
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', seeded_setup=True, route='requests')
    page = reader.page
    form = new_request(page, 'Record leave')
    form.locator('textarea:visible').first.press_sequentially('Agreed by phone')
    assert 'Staff 01' in page.content()
    reader.lose('coordinator')
    given = page.get_by_role('dialog', name='What you typed', exact=True)
    expect(given.get_by_role('textbox')).to_have_value('Agreed by phone', timeout=RELOADED)
    expect(page.locator('dialog form')).to_have_count(0)
    assert 'Staff 01' not in page.content()


def test_a_page_signed_out_by_another_department_starts_again_when_it_is_used(browser, live_server, h):
    """The other order: a read of the page's own is refused before its stream learns of the other department. The page is
    covered by the sign-in at once, over an open form too; coming back to the tab starts it again for that department."""
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', seeded_setup=True, route='schedule/week/2026-10-06?edit=none')
    other = second_department(h)
    add_role(h, reader.who, other)
    page = reader.page
    week(page, h)
    page.get_by_role('button', name='New rota', exact=True).click()
    expect(page.locator('dialog[open] form')).to_be_visible()
    reads_settled(page)
    sign_in_elsewhere(reader, live_server, other)
    page.evaluate("dispatchEvent(new CustomEvent('rota-saved', {detail: {replayed: true}}))")  # the page reads again
    expect(page.locator('dialog.login-resume')).to_be_visible(timeout=RELOADED)
    page.evaluate("dispatchEvent(new Event('focus'))")
    started_elsewhere(page, h)
