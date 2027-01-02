"""An account for plans and billing alone in the real app: it stays on its page when a read fails, asks for nothing it may not
read, and is signed out only when its session or role really ended. Beside another role nothing changes."""
import json
import re
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect
from sqlalchemy import delete, update

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .governance_support import identity
from .test_api_route_signed_out_sweep import PUBLIC_ROUTES
from .test_browser import browser, expect_loaded, live_server, navigate, reads_settled, sign_in  # noqa: F401
from .test_browser_access_pages import RELOADED, Reader

pytestmark = pytest.mark.browser
ALLOWED = {path for method, path in {*s.BILLING_ROUTE_ALLOWLIST, *PUBLIC_ROUTES} if method == 'GET'}
FAILURES = {'500': (500, 'INTERNAL_ERROR'), '503': (503, 'DATABASE_UNAVAILABLE'), 'no answer': None}


def reader(h, roles):
    name = 'plans_' + '_'.join(roles)
    identity(h, name, roles, person=h.seed['people'][0] if 'staff' in roles else None)
    return name


def asked(page):
    """Every request of the page from here on, as (method, path)."""
    seen = []
    page.on('request', lambda request: seen.append((request.method, urlsplit(request.url).path)))
    return seen


def fail_billing(page, failure):
    def answer(route):
        if failure is None:
            route.abort()
        else:
            status, code = failure
            route.fulfill(status=status, json={'error': {'code': code, 'message': 'Synthetic failure'}})
    page.route('**/api/billing', answer)


def account_menu(page):
    page.get_by_role('button', name=re.compile(r'^Account menu, ')).click()
    return page.get_by_role('dialog', name='Account')


def test_a_billing_only_account_reads_only_what_it_may_and_sees_only_its_page(browser, live_server, h):
    context, page = sign_in(browser, live_server, reader(h, ['billing']))
    try:
        seen, refused = asked(page), []
        page.on('response', lambda r: refused.append((r.status, r.url)) if r.status in (401, 403) else None)
        page.goto(live_server + '/#home')  # where a sign-in at an identity provider returns to
        page.reload()
        expect_loaded(page, 'configuration/plan-and-billing')
        reads_settled(page)
        reads = {path for method, path in seen if method == 'GET' and path.startswith('/api/')}
        assert {'/api/me', '/api/billing', '/api/billing/account'} <= reads <= ALLOWED, reads - ALLOWED
        assert not refused, refused
        expect(page.locator('#department-nav [data-route]')).to_have_count(1)
        expect(page.locator('#department-nav [data-route=configuration]')).to_have_count(1)
        expect(page.locator('.topbar .bell')).to_have_count(0)
        expect(page.get_by_role('button', name='Send feedback', exact=True)).to_have_count(0)
        menu = account_menu(page)
        expect(menu.get_by_role('menuitem', name='Sign out', exact=True)).to_be_visible()
        expect(menu.get_by_role('menuitem', name=re.compile('^(Notifications|Send feedback|My feedback|What’s new)'))).to_have_count(0)
        page.keyboard.press('Escape')
        page.keyboard.press('Control+Shift+F')
        expect(page.locator('dialog[open]')).to_have_count(0)
        page.keyboard.press('Control+k')
        options = page.get_by_role('listbox').get_by_role('option')
        expect(options.filter(has_text='Plan & billing')).not_to_have_count(0)
        expect(options.filter(has_text=re.compile('^(Home|Inbox|Send feedback|My feedback|What’s new)'))).to_have_count(0)
        page.keyboard.press('Escape')
        page.locator('[data-brand-home]').click()
        expect_loaded(page, 'configuration/plan-and-billing')
        assert not refused, refused
    finally:
        context.close()


@pytest.mark.parametrize('roles', [['billing', 'staff'], ['billing', 'admin']])
def test_beside_another_role_every_page_and_control_stays(browser, live_server, h, roles):
    context, page = sign_in(browser, live_server, reader(h, roles))
    try:
        expect_loaded(page, 'home')
        expect(page.locator('#department-nav [data-route=home]')).to_have_count(1)
        expect(page.locator('.topbar .bell')).to_have_count(1)
        expect(page.locator('.app-footer').get_by_role('button', name='Send feedback', exact=True)).to_have_count(1)
        menu = account_menu(page)
        for label in ('Notifications', 'Send feedback', 'My feedback', 'What’s new'):
            expect(menu.get_by_role('menuitem', name=re.compile('^' + label))).to_have_count(1)
    finally:
        context.close()


@pytest.mark.parametrize('failure', FAILURES)
@pytest.mark.parametrize('roles', [['billing'], ['billing', 'staff'], ['billing', 'admin']])
def test_a_failed_plan_read_stays_on_the_page_with_retry(browser, live_server, h, roles, failure):
    context, page = sign_in(browser, live_server, reader(h, roles))
    try:
        fail_billing(page, FAILURES[failure])
        seen = asked(page)
        page.goto(live_server + '/#configuration/billing')
        page.reload()
        retry = page.locator('#main').get_by_role('button', name='Retry', exact=True).first
        expect(retry).to_be_visible(timeout=20000)
        reads_settled(page)
        expect(page.get_by_label('Username or email', exact=True)).to_have_count(0)
        expect(page.get_by_role('button', name=re.compile(r'^Account menu, '))).to_be_visible()
        if roles == ['billing']:
            assert '/api/pulse' not in {path for _, path in seen}
        page.unroute('**/api/billing')
        retry.click()
        expect_loaded(page, 'configuration/plan-and-billing')
        expect(page.locator('#main').get_by_role('button', name='Retry', exact=True)).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('noticed', ['failed plan read', 'connection back'])
@pytest.mark.parametrize('withdrawn', ['session', 'role'])
def test_a_withdrawn_billing_only_account_is_signed_out_by_the_next_check(browser, live_server, h, withdrawn, noticed):
    name = reader(h, ['billing'])
    context, page = sign_in(browser, live_server, name)

    def withdraw():
        with transaction(h.app.state.engine, write=True) as db:
            who = h.seed['identities'][name]
            db.execute(update(m.Session).where(m.Session.identity_id == who).values(revoked=True) if withdrawn == 'session'
                       else delete(m.RoleBinding).where(m.RoleBinding.identity_id == who))

    def fail(route):
        withdraw()
        route.abort()
    try:
        expect_loaded(page, 'configuration/plan-and-billing')
        seen, answers = asked(page), []
        page.on('response', lambda r: answers.append(r.status) if urlsplit(r.url).path == '/api/me' else None)
        if noticed == 'failed plan read':  # its account was read, then the plan got no answer: the app asks for the account again
            page.route('**/api/billing', fail)
            page.reload()
        else:
            context.set_offline(True)
            expect(page.locator('#connection')).to_contain_text('Offline')
            withdraw()
            context.set_offline(False)
        expect(page.get_by_label('Username or email', exact=True)).to_be_visible(timeout=20000)
        # Withdrawn access takes the page away; an ended session, as for every account, hides it under the sign-in.
        expect(page.locator('.config-pane')).to_be_hidden()
        if withdrawn == 'role':
            expect(page.locator('.config-pane')).to_have_count(0)
        assert (401 if withdrawn == 'session' else 403) in answers, answers
        assert '/api/pulse' not in {path for _, path in seen}
    finally:
        context.close()


def remembered(page):
    """The start-up reads this browser keeps, as (roles, paths)."""
    kept = page.evaluate("JSON.parse(localStorage.getItem('rota.first-reads') || 'null')")
    return kept and (json.loads(kept['account'])[2], {urlsplit(read).path for reads in kept['reads'].values() for read in reads})


@pytest.mark.full_browser  # The shell reports alerts as denied, and the settings then show other controls.
@pytest.mark.parametrize('address', ['home', 'configuration/plan-and-billing', 'schedule'])
def test_plan_and_billing_opens_alone_once_it_is_the_only_page_left(browser, live_server, h, address):
    """A window, a panel and what the browser remembers belong to the access before: none of them outlives it."""
    reader = Reader(browser, live_server, h, 'staff', 'billing')
    page = reader.page
    try:
        navigate(page, address)
        reads_settled(page)
        if address == 'home':
            page.locator('.app-footer').get_by_role('button', name='Send feedback', exact=True).click()
            expect(page.get_by_role('dialog', name='Send feedback')).to_be_visible()
        elif address == 'schedule':
            page.reload()
            expect_loaded(page, 'schedule')
            reads_settled(page)
            roles, paths = remembered(page)
            assert set(roles) == {'staff', 'billing'} and paths - ALLOWED
        else:
            account_menu(page).get_by_role('menuitem', name=re.compile('^Notifications')).click()
            expect(page.locator('.dock-panel.np-panel')).to_be_visible()
        reader.lose('staff')
        expect(page.locator('.topbar .bell')).to_have_count(0, timeout=RELOADED)
        expect_loaded(page, 'configuration/plan-and-billing')
        assert urlsplit(page.url).fragment == 'configuration/plan-and-billing'
        expect(page.locator('.config-pane')).to_have_attribute('data-kind', 'billing')
        expect(page.locator('dialog[open], .dock-panel')).to_have_count(0)
        expect(page.get_by_role('heading', name='Restricted page', exact=True)).to_have_count(0)
        reads_settled(page)
        roles, paths = remembered(page) or (['billing'], set())
        assert roles == ['billing'] and paths <= ALLOWED, (roles, paths - ALLOWED)
        seen = asked(page)
        page.reload()
        expect_loaded(page, 'configuration/plan-and-billing')
        reads_settled(page)
        assert '/api/pulse' not in {path for _, path in seen}
    finally:
        reader.context.close()
