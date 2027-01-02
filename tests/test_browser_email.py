"""Configuration › Email, a coordinator's Microsoft mailbox, and an announcement's email choice, receipts and reminder.
No mail is sent and Microsoft is never contacted: its sign-in page and token answer are synthetic."""
import re

from playwright.sync_api import expect
import pytest

from apps.api import models as m
from apps.api.db import transaction
from .test_browser import browser, live_server, sign_in, navigate, pause_clock  # noqa: F401
from .test_mailboxes import CLIENT, TENANT, mailbox, tokens  # noqa: F401

pytestmark = pytest.mark.browser


def email_settings(h, **value):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).email_settings = value


def announce(h, **changes):
    return h.configure('department_content', {'name': 'Synthetic notice', 'description': 'Synthetic details', 'starts_on': '2026-01-01',
                                              'audience': {'everyone': True}, 'notify': False, **changes}, role='coordinator')


def test_admin_sets_up_the_department_address_and_undoes_it(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page, 'configuration/email')
        page.get_by_label('Send from the department address', exact=True).check()
        # Correct the first problem and move on before Save's deferred validation focus runs.
        pause_clock(page)
        page.get_by_role('button', name='Save settings').click()
        expect(page.get_by_role('dialog')).to_have_count(0)  # the address is missing: said on its field, nothing sent
        address = page.get_by_label('Sender address', exact=True)
        expect(address).to_have_attribute('aria-invalid', 'true')
        address.fill('rota@example.test')
        username = page.get_by_label('Mail server username', exact=True)
        username.focus()
        page.clock.run_for(1)
        page.clock.resume()
        page.keyboard.insert_text('synthetic-user')
        assert (address.input_value(), username.input_value()) == ('rota@example.test', 'synthetic-user')
        expect(page.get_by_text('password is not set on this server')).to_be_visible()
        assert page.locator('.config-pane input[type=password]').count() == 0, 'a deployment secret has no field'
        page.get_by_role('button', name='Save settings').click()
        dialog = page.get_by_role('dialog', name='Save email settings')
        dialog.get_by_label('Reason').fill('Synthetic set-up')
        dialog.get_by_role('button', name='Save settings').click()
        expect(page.get_by_text('Email settings saved.').first).to_be_visible()
        saved = h.get('admin', '/api/email/settings')['value']
        assert saved['smtp_enabled'] and saved['sender_address'] == 'rota@example.test'
        page.get_by_role('button', name='Undo').first.click()
        expect(page.get_by_label('Sender address', exact=True)).to_have_value('')
        assert not h.get('admin', '/api/email/settings')['value']['smtp_enabled']
    finally:
        context.close()


@pytest.fixture
def microsoft_answers(h, mailbox, monkeypatch):
    """Requested before live_server: the server is forked with the synthetic token answer already in place."""
    tokens(monkeypatch)


def test_coordinator_connects_and_disconnects_their_own_mailbox(browser, h, microsoft_answers, live_server):
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        # Microsoft's page, played here: it sends the browser straight back with a code.
        def microsoft(route):
            state = re.search(r'[?&]state=([^&]+)', route.request.url).group(1)
            back = f'{live_server}/api/email/microsoft/callback?state={state}&code=synthetic-code'
            route.fulfill(content_type='text/html', body=f'<!doctype html><title>Synthetic</title><script>location.replace({back!r})</script>')
        context.route('https://login.microsoftonline.com/**', microsoft)
        navigate(page, 'configuration/email')
        expect(page.get_by_label('Sender address', exact=True)).to_have_count(0)  # the department's settings are the admin's
        page.get_by_role('button', name='Connect with Microsoft').click()
        expect(page.get_by_text('Mailbox connected.').first).to_be_visible()
        expect(page.locator('.mailbox').get_by_text('Connected', exact=True)).to_be_visible()
        assert page.evaluate('location.hash') == '#configuration/email'
        page.get_by_role('button', name='Disconnect').click()
        page.get_by_role('button', name='Disconnect?').click()
        expect(page.locator('.mailbox').get_by_text('Not connected')).to_be_visible()
        assert h.get('coordinator', '/api/email/microsoft') == {'connected': False}
    finally:
        context.close()


def test_refused_microsoft_sign_in_comes_back_to_the_page(h, mailbox):
    client = h.client('coordinator')
    response = client.get('/api/email/microsoft/callback', params={'state': 'unknown', 'error': 'access_denied'},
                          headers={'Accept': 'text/html,application/xhtml+xml'}, follow_redirects=False)
    assert response.status_code == 303 and response.headers['location'] == '/#configuration/email?mailbox=failed'
    assert response.headers['cache-control'] == 'no-store'


def test_announcement_email_choice_receipts_reminder_and_draft(browser, live_server, h):
    email_settings(h, smtp_enabled=True, smtp_host='smtp.example.test', sender_address='rota@example.test')
    row = announce(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'configuration/announcements')
        line = page.locator('.config-pane tbody tr').filter(has_text='Synthetic notice')
        line.get_by_role('button', name='Edit').click()
        dialog = page.get_by_role('dialog', name='Edit announcement')
        dialog.get_by_label('Email', exact=True).select_option(label='Also send by email')
        dialog.get_by_role('button', name='Save version').click()
        expect(dialog).to_have_count(0)
        saved = next(r for r in h.get('coordinator', '/api/content')['items'] if r['id'] == row['record']['id'])
        assert saved['also_email'] is True

        line.get_by_role('button', name=re.compile('^Who')).click()
        who = page.get_by_role('region', name='Synthetic notice')
        expect(who.get_by_role('status').first).to_contain_text('read')
        who.get_by_role('button', name=re.compile('^Remind the other')).click()
        expect(page.get_by_text(re.compile(r'Reminder sent to \d')).first).to_be_visible()
        page.keyboard.press('Escape')

        line.locator('[aria-haspopup=menu]').first.click()
        page.get_by_role('menuitem', name='Email and draft').click()
        email = page.get_by_role('region', name='Email: Synthetic notice')
        expect(email.get_by_text('The department address')).to_be_visible()
        with page.expect_download() as downloaded:
            email.get_by_role('button', name='Download draft').click()
        assert downloaded.value.suggested_filename == 'announcement.eml'
    finally:
        context.close()


def test_a_sender_that_was_turned_off_does_not_keep_an_announcement_from_being_edited(browser, live_server, h):
    both = {'smtp_enabled': True, 'smtp_host': 'smtp.example.test', 'sender_address': 'rota@example.test',
            'm365_enabled': True, 'm365_tenant_id': TENANT, 'm365_client_id': CLIENT}
    email_settings(h, **both)
    row = announce(h, also_email=True, email_sender='microsoft')['record']
    email_settings(h, **{**both, 'm365_enabled': False})
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'configuration/announcements')
        page.locator('.config-pane tbody tr').filter(has_text='Synthetic notice').get_by_role('button', name='Edit').click()
        dialog = page.get_by_role('dialog', name='Edit announcement')
        expect(dialog.get_by_label('Email', exact=True)).to_be_visible()
        dialog.get_by_role('button', name='Save version').click()
        expect(dialog).to_have_count(0)
    finally:
        context.close()
    saved = next(r for r in h.get('coordinator', '/api/content')['items'] if r['id'] == row['id'])
    assert saved['also_email'] is True and saved['email_sender'] is None and saved['email_sender_identity_id'] is None
