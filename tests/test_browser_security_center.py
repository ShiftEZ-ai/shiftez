"""Security Center keeps account controls usable on desktop and phone widths."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401

pytestmark = pytest.mark.browser

STATE = {
    'mfa': {'totp_enabled': True, 'recovery_codes_remaining': 8},
    'passkeys': [{'id': 'passkey-1', 'name': 'Synthetic laptop', 'created_at': '2026-01-01T00:00:00Z'}],
    'sessions': [{'id': 'session-1', 'device_label': 'Synthetic laptop', 'network_label': 'Synthetic network', 'current': True,
                  'created_at': '2026-01-01T00:00:00Z'}],
    'organisation': {'sso_enabled': True, 'issuer': 'https://idp.example.test', 'client_id': 'synthetic-client'},
    'session_policy': {'idle_minutes': 60, 'max_hours': 8},
}


@pytest.mark.parametrize('viewport', [None, {'width': 390, 'height': 844}], ids=['desktop', 'phone'])
def test_security_center_shows_account_and_org_controls(browser, live_server, viewport):  # noqa: F811
    context, page = sign_in(browser, live_server, 'admin', viewport=viewport)
    try:
        def security_route(route):
            route.fulfill(status=200, content_type='application/json', body=__import__('json').dumps(STATE))
        page.route('**/api/security', security_route)
        page.route('**/api/security-center', security_route)
        navigate(page, 'security')
        expect(page.get_by_role('heading', name='Security Center', exact=True)).to_be_visible()
        expect(page.get_by_role('heading', name='Authenticator app', exact=True)).to_be_visible()
        expect(page.get_by_role('heading', name='Passkeys', exact=True)).to_be_visible()
        expect(page.get_by_role('heading', name='Active sessions', exact=True)).to_be_visible()
        expect(page.get_by_role('heading', name='Organisation security', exact=True)).to_be_visible()
        expect(page.get_by_text('Synthetic laptop', exact=True)).to_be_visible()
    finally:
        context.close()
