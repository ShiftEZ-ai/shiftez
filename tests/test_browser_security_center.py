"""Security Center keeps account controls usable on desktop and phone widths."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401

pytestmark = pytest.mark.browser

STATE = {
    'capabilities': {
        'mfa.totp.setup': True, 'mfa.totp.verify': True, 'mfa.totp.recovery_codes': True,
        'passkeys.read': True, 'passkeys.create': True, 'passkeys.delete': True,
        'sessions.read': True, 'sessions.revoke': True, 'sessions.revoke_other': True, 'sessions.revoke_all': True,
        'organisation.read': True, 'organisation.write': True,
    },
    'mfa': {'totp_enabled': True, 'recovery_codes_remaining': 8},
    'passkeys': [{'id': 'passkey-1', 'name': 'Synthetic laptop', 'created_at': '2026-01-01T00:00:00Z'}],
    'sessions': [{'id': 'session-1', 'device_label': 'Synthetic laptop', 'network_label': 'Synthetic network', 'current': True,
                  'created_at': '2026-01-01T00:00:00Z'}],
    'organisation': {'sso_enabled': True, 'issuer': 'https://idp.example.test', 'client_id': 'synthetic-client'},
    'session_policy': {'idle_minutes': 60, 'max_hours': 8},
}

READ_ONLY_STATE = {**STATE, 'capabilities': {'sessions.read': True}}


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
        expect(page.get_by_text('Synthetic laptop', exact=True).first).to_be_visible()
    finally:
        context.close()


def test_security_center_missing_endpoints_is_actionable(browser, live_server):  # noqa: F811
    context, page = sign_in(browser, live_server, 'admin')
    try:
        def missing_route(route):
            route.fulfill(status=404, content_type='application/json', body='{"detail":"Not Found"}')

        page.route('**/api/security', missing_route)
        page.route('**/api/security-center', missing_route)
        navigate(page, 'security', alert=True)
        expect(page.get_by_text('Security Center is unavailable on this deployment.', exact=False)).to_be_visible()
        expect(page.get_by_text('Ask an administrator to enable the security endpoints for this deployment, then retry.', exact=False)).to_be_visible()
        expect(page.get_by_role('button', name='Retry loading Security Center', exact=True)).to_be_visible()
        expect(page.get_by_role('heading', name='Authenticator app', exact=True)).not_to_be_visible()
    finally:
        context.close()


def test_security_center_mutation_endpoint_gap_is_actionable(browser, live_server):  # noqa: F811
    context, page = sign_in(browser, live_server, 'admin')
    try:
        def state_route(route):
            route.fulfill(status=200, content_type='application/json', body=__import__('json').dumps(STATE))

        def method_gap(route):
            route.fulfill(status=405, content_type='application/json', body='{"detail":"Method Not Allowed"}')

        page.route('**/api/security', state_route)
        page.route('**/api/security-center', state_route)
        page.route('**/api/security/mfa/totp/recovery-codes', method_gap)
        page.route('**/api/security/mfa/recovery-codes', method_gap)
        navigate(page, 'security', alert=True)
        page.get_by_role('button', name='Regenerate recovery codes', exact=True).click()
        expect(page.get_by_text('This Security Center action is unavailable on this deployment.', exact=False)).to_be_visible()
        expect(page.get_by_text('Ask an administrator to enable the security endpoints for this deployment, then retry.', exact=False)).to_be_visible()
        expect(page.get_by_role('button', name='Regenerate recovery codes', exact=True)).not_to_be_visible()
        expect(page.get_by_text('Authenticator enabled.', exact=True)).not_to_be_visible()
    finally:
        context.close()


def test_security_center_read_only_contract_hides_mutations(browser, live_server):  # noqa: F811
    context, page = sign_in(browser, live_server, 'admin')
    try:
        def state_route(route):
            route.fulfill(status=200, content_type='application/json', body=__import__('json').dumps(READ_ONLY_STATE))

        page.route('**/api/security', state_route)
        page.route('**/api/security-center', state_route)
        navigate(page, 'security', alert=True)
        expect(page.get_by_role('heading', name='Active sessions', exact=True)).to_be_visible()
        expect(page.get_by_text('Synthetic laptop', exact=True).first).to_be_visible()
        for name in ('Set up authenticator', 'Regenerate recovery codes', 'Add passkey', 'Remove',
                     'Sign out', 'Sign out other sessions', 'Sign out all sessions', 'Save organisation security'):
            expect(page.get_by_role('button', name=name, exact=True)).not_to_be_visible()
        expect(page.locator('form')).to_have_count(0)
        expect(page.get_by_text('Authenticator changes are unavailable on this deployment.', exact=False)).to_be_visible()
        expect(page.get_by_text('Passkey details are unavailable on this deployment.', exact=False)).to_be_visible()
        expect(page.get_by_text('Session sign-out actions are unavailable on this deployment.', exact=False)).to_be_visible()
    finally:
        context.close()


def test_security_center_without_capabilities_is_unavailable_and_has_no_actions(browser, live_server):  # noqa: F811
    context, page = sign_in(browser, live_server, 'admin')
    try:
        def state_route(route):
            route.fulfill(status=200, content_type='application/json', body=__import__('json').dumps({
                'mfa': STATE['mfa'], 'sessions': STATE['sessions'], 'organisation': STATE['organisation'],
            }))

        page.route('**/api/security', state_route)
        page.route('**/api/security-center', state_route)
        navigate(page, 'security', alert=True)
        expect(page.get_by_text('Security Center is unavailable on this deployment.', exact=True)).to_be_visible()
        expect(page.get_by_text('This deployment did not advertise any enforceable Security Center actions.', exact=False)).to_be_visible()
        expect(page.locator('button').filter(has_text='Set up authenticator')).to_have_count(0)
        expect(page.locator('form')).to_have_count(0)
    finally:
        context.close()
