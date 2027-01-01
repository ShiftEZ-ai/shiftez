"""Real signed-out support intake and public service checks, separate from the operator app."""
import re
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from .route_screens import AXE, VIEWPORTS, axe_faults
from .test_browser import browser, live_server, new_context, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def choose_report(page):
    page.get_by_label('Report type').select_option('support')
    page.get_by_label('Affected area').select_option('calendar')
    page.get_by_label('What happened?').select_option('error')


@pytest.mark.parametrize('device', ['desktop', 'phone'])
def test_signed_out_status_and_receipt(browser, live_server, device):
    with new_context(browser, viewport=VIEWPORTS[device], color_scheme='dark' if device == 'phone' else 'light') as context:
        page = context.new_page()
        page.goto(live_server)
        link = page.get_by_role('link', name='Service status and support')
        expect(link).to_have_attribute('href', '/status')
        seen = []
        page.on('request', lambda r: seen.append(r) if r.resource_type in ('fetch', 'xhr') else None)
        with page.expect_response(live_server + '/status') as shell:
            link.click()
        policy = shell.value.headers['content-security-policy']
        assert "script-src 'self'" in policy and "style-src 'self'" in policy and 'unsafe-inline' not in policy
        assert shell.value.headers['cache-control'] == 'no-store'
        expect(page.locator('#components li')).to_have_count(3)
        expect(page.locator('script[type=module]')).to_have_attribute('src', re.compile(r'/assets/[a-f0-9]{64}/status_page\.js'))
        expect(page.locator('textarea,input,[contenteditable]')).to_have_count(0)
        assert not axe_faults(page, AXE.read_text(encoding='utf-8'))
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')

        send = page.get_by_role('button', name='Send report')
        send.click()
        expect(page.get_by_label('Report type')).to_be_focused()
        expect(page.locator('[aria-invalid=true]')).to_have_count(3)
        choose_report(page)
        with page.expect_response(live_server + '/api/status/intake') as sent:
            send.click()
        assert sent.value.status == 201
        assert sent.value.request.post_data_json == {'kind': 'support', 'area': 'calendar', 'symptom': 'error'}
        expect(page.get_by_role('status')).to_contain_text(sent.value.json()['id'])
        expect(send).to_be_hidden()
        assert [(r.method, urlsplit(r.url).path) for r in seen] == [('GET', '/api/status'), ('POST', '/api/status/intake')]
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')


def test_account_entry_never_reads_the_signed_in_shell(browser, live_server):
    context, app = sign_in(browser, live_server, 'staff')
    try:
        app.locator('.sidebar .account-button').click()
        link = app.get_by_role('menuitem', name=re.compile('Service status and support'))
        with context.expect_page() as opened:
            link.click()
        page = opened.value
        expect(page).to_have_url(live_server + '/status')
        expect(page.locator('#components li')).to_have_count(3)
        # Capture from navigation onward, including the first startup reads, in a browser with a real session.
        seen = []
        page.on('request', lambda r: seen.append(r) if r.resource_type in ('fetch', 'xhr') else None)
        page.reload()
        expect(page.locator('#components li')).to_have_count(3)
        choose_report(page)
        page.get_by_role('button', name='Send report').click()
        expect(page.get_by_role('status')).to_contain_text('Report received')
        assert [(r.method, urlsplit(r.url).path) for r in seen] == [('GET', '/api/status'), ('POST', '/api/status/intake')]
        for request in seen:
            assert not {'cookie', 'authorization', 'referer', 'x-csrf-token'} & request.all_headers().keys()
    finally:
        context.close()


def test_outage_recovery_and_active_notice_with_fresh_heartbeat(browser, live_server):
    with new_context(browser) as context:
        page = context.new_page()
        page.route('**/api/status', lambda route: route.abort())
        page.goto(live_server + '/status')
        expect(page.locator('#summary')).to_contain_text('Service checks unavailable')
        expect(page.locator('#checks')).to_be_hidden()
        status = {
            'observed_at': '2026-12-30T10:00:00Z', 'status': 'operational',
            'components': [{'name': name, 'status': 'operational'} for name in ('api', 'database', 'worker')],
            'notices': [
                {'kind': 'incident', 'component': 'worker', 'state': 'investigating', 'starts_at': '2026-12-30T09:00:00Z'},
                {'kind': 'maintenance', 'component': 'database', 'state': 'scheduled',
                 'starts_at': '2026-12-31T09:00:00Z', 'ends_at': '2026-12-31T10:00:00Z'},
            ],
        }
        page.route('**/api/status', lambda route: route.fulfill(json=status))
        page.get_by_role('button', name='Refresh').click()
        expect(page.locator('#summary')).to_have_text('Active incident')
        expect(page.locator('#notices li')).to_have_count(2)
        expect(page.locator('#notices li').first).to_contain_text('Investigating')
        expect(page.locator('#notices li').last).to_contain_text('Scheduled')
        expect(page.locator('#notices li').last).to_contain_text('11:00')
        expect(page.locator('#notices li').last).to_contain_text('12:00')


def test_offline_then_rate_limit_and_unconfirmed_delivery(browser, live_server):
    with new_context(browser) as context:
        page = context.new_page()
        attempts = []

        def respond(route):
            attempts.append(route.request.method)
            route.fulfill(status=429 if len(attempts) == 1 else 500, json={'detail': 'private diagnostics'})

        page.route('**/api/status/intake', respond)
        page.goto(live_server + '/status')
        choose_report(page)
        send = page.get_by_role('button', name='Send report')
        feedback = page.get_by_role('status')
        context.set_offline(True)
        page.wait_for_function('!navigator.onLine')
        send.click()
        expect(feedback).to_contain_text('Offline')
        assert not attempts
        context.set_offline(False)
        page.wait_for_function('navigator.onLine')
        send.click()
        expect(feedback).to_have_text('Too many reports. Try again later.')
        expect(page.get_by_label('Affected area')).to_have_value('calendar')
        send.click()
        expect(feedback).to_contain_text('Delivery uncertain')
        expect(send).to_be_disabled()
        expect(page.locator('body')).not_to_contain_text('private diagnostics')
        assert attempts == ['POST', 'POST']
