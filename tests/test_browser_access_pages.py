"""Every page follows its reader's access: what a role or a department showed goes with it, and only that."""
import re

import pytest
from playwright.sync_api import expect

from .governance_support import identity, second_department
from .test_browser import TEST_PASSWORD, browser, draft_chip, holding, live_server, navigate, planner_tool, reads_settled, sign_in, wait_held  # noqa: F401
from .test_browser_requests import new_request
from .test_browser_published_currency import RELOADED, WIDE, Other, at, duty, open_export, rota, week  # noqa: F401

pytestmark = pytest.mark.browser


def binding(h, who, role):
    return next(b for b in h.get('admin', '/api/access')['bindings'] if b['identity_id'] == who and b['role'] == role)


class Reader:
    """Someone with `roles`, on their own page; `lose` takes roles away through another session on the live server."""
    def __init__(self, browser, origin, h, *roles):
        self.who, self.h = identity(h, 'changing-reader', list(roles), person=h.seed['people'][1]), h
        self.held = {role: binding(h, self.who, role) for role in roles}
        self.admin = Other(browser, origin, 'admin')
        self.context, self.page = sign_in(browser, origin, 'changing-reader', viewport=WIDE)

    def lose(self, *roles):
        for role in roles:
            b = self.held[role]
            self.admin.command('role.revoke', {'reason': 'Cover ended'}, b['id'], b['revision'])


def hold(page):
    """Keeps the page busy (an open menu), so an ordinary live update would wait."""
    page.evaluate("document.querySelector('#main').firstElementChild.dataset.before = ''")
    page.get_by_role('button', name=re.compile('^Account menu, ')).click()
    expect(page.locator('.popover')).to_be_visible()


# Every page with team content (app.ts paths `holds`), and a role whose loss takes it away.
PAGES = {'home': 'coordinator', 'requests': 'coordinator', 'people': 'coordinator', 'programmes': 'coordinator',
         'insights/fairness': 'coordinator', 'insights/exports': 'coordinator', 'rules': 'coordinator',
         'configuration': 'coordinator', 'access/routes': 'coordinator', 'system/bulk': 'coordinator'}


@pytest.mark.parametrize('address', PAGES)
def test_a_page_goes_with_the_role_that_showed_it(browser, live_server, h, address):
    rota(h)
    reader = Reader(browser, live_server, h, 'staff', PAGES[address])
    navigate(reader.page, address)
    hold(reader.page)
    reader.lose(PAGES[address])
    expect(reader.page.locator('[data-before], .popover')).to_have_count(0)
    expect(reader.page.get_by_role('status').filter(has_text='Your access changed.')).to_be_visible(timeout=RELOADED)


def test_a_focused_search_never_keeps_the_people_list(browser, live_server, h):
    rota(h)
    reader = Reader(browser, live_server, h, 'staff', 'coordinator')
    page = reader.page
    navigate(page, 'people')
    page.locator('#main input[type=search]').first.fill('Staff')
    page.evaluate("document.querySelector('#main').firstElementChild.dataset.before = ''")
    reader.lose('coordinator')
    expect(page.locator('[data-before]')).to_have_count(0)


@pytest.mark.parametrize('open_', ['nothing', 'duty', 'export', 'form'])
def test_a_role_that_still_reads_the_rota_keeps_it(browser, live_server, h, open_):
    """Coordinator to auditor: the published rota, its panel and its export stay; what only a coordinator edits closes."""
    rota(h)
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', 'auditor')
    page = reader.page
    week(page, h)
    page.evaluate("""chip => {window.emptied = 0; new MutationObserver(() => {
        if (!document.querySelector('#main ' + chip)) window.emptied++;})
        .observe(document.body, {childList: true, subtree: true});}""", draft_chip(h.seed['people'][0]))
    if open_ == 'duty':
        duty(page, h, 0).click()
    elif open_ == 'export':
        dialog = open_export(page)
        # A message with an action goes in the same step that decides what stays open (app.ts closeOpened).
        page.evaluate("""() => {const tray = document.querySelector('#toast-tray') || document.body.appendChild(Object.assign(document.createElement('div'), {id: 'toast-tray'}));
            tray.append(Object.assign(document.createElement('div'), {className: 'toast with-action', id: 'offer'}));}""")
        expect(page.locator('#offer')).to_have_count(1)
    elif open_ == 'form':
        page.get_by_role('button', name='New rota', exact=True).click()
        expect(page.locator('dialog[open] form')).to_be_visible()
    reader.lose('coordinator')
    if open_ == 'export':
        expect(page.locator('#offer')).to_have_count(0)
        expect(dialog).to_be_visible()
        page.keyboard.press('Escape')
    else:
        expect(page.locator('dialog[open]')).to_have_count(0)
    expect(page.get_by_role('button', name='New rota', exact=True)).to_have_count(0, timeout=RELOADED)
    expect(duty(page, h, 0)).to_have_count(1)
    expect(page.locator('#main [inert]')).to_have_count(0)
    if open_ == 'duty':
        expect(page.locator('.dock-panel')).to_contain_text('Staff 01')
        expect(page.locator('.dock-panel').get_by_role('button', name='Add a person', exact=True)).to_have_count(0)
    assert page.evaluate('window.emptied') == 0


SESSIONS = '**/api/schedule/sessions?*'  # what every draw of the week waits for


@pytest.mark.parametrize('order', ['redraw first', 'redraw second', 'read fails'])
def test_the_page_kept_for_new_roles_can_be_used_again(browser, live_server, h, order):
    """While the page is drawn for the new roles the old one stays, not to be used. A quiet redraw of the page's own meets
    that draw, before or after it, and the reader has opened the account menu: the page never stays unusable."""
    rota(h)
    reader = Reader(browser, live_server, h, 'staff', 'coordinator', 'auditor')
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
            for route in held.routes.pop(SESSIONS):
                route.abort()
            page.unroute(SESSIONS)
        else:
            page.get_by_role('button', name=re.compile('^Account menu, ')).click()
            expect(page.locator('.popover')).to_be_visible()
            held.release(SESSIONS)
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule', timeout=RELOADED)
        expect(page.locator('#main [inert], #main [data-earlier]')).to_have_count(0)
    if order == 'read fails':
        page.locator('#main').get_by_role('button', name='Retry', exact=True).click()
    else:
        page.keyboard.press('Escape')
    duty(page, h, 0).click(timeout=RELOADED)
    expect(page.locator('.dock-panel')).to_contain_text('Staff 01')


@pytest.mark.parametrize('kept', ['staff', 'auditor'])
def test_a_draft_closes_with_the_role_that_edits_it(browser, live_server, h, kept):
    """Staff read no draft; an auditor still reads it, without anything to edit it with."""
    w = h.shift(h.workspace('Draft rota'), at(6), at(6, 12), people=[h.seed['people'][0]])['workspace']
    reader = Reader(browser, live_server, h, kept, 'coordinator')
    page, chip, add = reader.page, draft_chip(h.seed['people'][0]), re.compile('^Add session')
    navigate(page, f"schedule/week/2026-10-06?edit={w['id']}")
    expect(page.locator(chip).first).to_be_visible()
    expect(page.get_by_role('button', name=add).first).to_be_visible()
    hold(page)
    reader.lose('coordinator')
    expect(page.locator('[data-before], .popover')).to_have_count(0)
    expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule', timeout=RELOADED)
    expect(page.locator(chip)).to_have_count(1 if kept == 'auditor' else 0)
    expect(page.get_by_role('button', name=add)).to_have_count(0)
    assert (w['id'] in page.url) == (kept == 'auditor')


@pytest.mark.parametrize('open_', ['nothing', 'duty', 'export', 'form'])
def test_another_department_starts_the_page_again(browser, live_server, h, open_):
    """The same browser signs in to another department in a second tab: the first tab's live stream then answers for that
    department, and everything of the first one goes before anything of the second is drawn."""
    rota(h)
    other = second_department(h)
    reader = Reader(browser, live_server, h, 'staff', 'coordinator')
    from apps.api import models as m
    from apps.api.db import transaction
    from datetime import date
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=reader.who, department_id=other, role='coordinator', starts_on=date(2020, 1, 1)))
    page = reader.page
    week(page, h)
    if open_ == 'duty':
        duty(page, h, 0).click()
    elif open_ == 'export':
        open_export(page)
    elif open_ == 'form':
        page.get_by_role('button', name='New rota', exact=True).click()
    page.evaluate("sessionStorage.setItem('seen', '')")
    reply = reader.context.request.post(live_server + '/auth/login', headers={'origin': live_server},
                                        data={'username': 'changing-reader', 'password': TEST_PASSWORD, 'department_id': other})
    assert reply.ok, reply.text()
    page.evaluate("window.dispatchEvent(new Event('job-subscriptions-changed'))")  # the stream connects again
    expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'home', timeout=RELOADED)
    expect(page.locator('dialog[open], .dock-panel')).to_have_count(0)
    expect(page.get_by_role('status').filter(has_text='a different account or department')).to_be_visible()
    assert h.seed['people'][0] not in page.content()
    navigate(page, 'schedule/week/2026-10-06?edit=none')
    expect(duty(page, h, 0)).to_have_count(0)


def test_a_form_of_other_people_gives_back_only_the_typed_words(browser, live_server, h):
    rota(h)
    reader = Reader(browser, live_server, h, 'staff', 'coordinator')
    page = reader.page
    navigate(page, 'requests')
    form = new_request(page, 'Record leave')
    form.locator('textarea:visible').first.press_sequentially('Agreed by phone')
    assert 'Staff 01' in page.content()
    reader.lose('coordinator')
    given = page.get_by_role('dialog', name='What you typed', exact=True)
    expect(given.get_by_role('textbox')).to_have_value('Agreed by phone', timeout=RELOADED)
    expect(page.locator('dialog form')).to_have_count(0)
    assert 'Staff 01' not in page.content()
