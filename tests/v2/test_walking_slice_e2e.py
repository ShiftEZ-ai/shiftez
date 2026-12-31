"""A small live v2 journey against FastAPI and Chromium."""
import re
import subprocess
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.test_browser import new_context, open_app
from tests.conftest import TEST_PASSWORD

ROOT = Path(__file__).parents[2]
pytest_plugins = ('tests.test_browser',)
pytestmark = pytest.mark.browser


def _assert_clean(page):
    expect(page.locator('[style]')).to_have_count(0)
    expect(page.locator('body')).to_be_visible()
    assert not page.evaluate("window.__v2CspViolations || 0")


def test_live_fastapi_v2_walking_slice(browser, live_server):
    dist_index = ROOT / 'apps' / 'web-v2' / 'dist' / 'index.html'
    if not dist_index.exists():
        subprocess.run(['npm', 'run', 'build'], cwd=ROOT / 'apps' / 'web-v2', check=True)
    context = new_context(browser)
    csp_violations = []
    page = context.new_page()
    page.on('console', lambda message: csp_violations.append(message.text) if message.type == 'error' and 'securitypolicyviolation' in message.text.lower() else None)
    page.on('pageerror', lambda error: csp_violations.append(str(error)))
    try:
        page.goto(f'{live_server}/v2/', wait_until='domcontentloaded')
        expect(page.get_by_role('heading', name='Sign in')).to_be_visible()
        _assert_clean(page)
        page.get_by_label('Email').fill('coordinator')
        page.get_by_label('Password').fill(TEST_PASSWORD)
        page.get_by_role('button', name='Sign in').click()
        page.wait_for_url(re.compile(r'/v2/'))
        expect(page.get_by_role('heading', name='Home')).to_be_visible()
        for route, heading in (
            ('schedule', 'Schedule'),
            ('people', 'People'),
            ('requests', 'Requests'),
            ('rules', 'Rules'),
            ('configuration/locations', 'Locations'),
            ('inbox', 'Inbox'),
        ):
            page.goto(f'{live_server}/v2/#{route}', wait_until='domcontentloaded')
            expect(page.get_by_role('heading', name=re.compile(heading, re.IGNORECASE))).to_be_visible()
            _assert_clean(page)
        page.get_by_role('button', name='Account').click()
        with page.expect_response(lambda response: '/api/ui-preference' in response.url) as preference_response:
            page.get_by_role('menuitem', name='Switch to classic UI').click()
        set_cookie = preference_response.value.header_value('set-cookie') or ''
        assert 'rota_ui=v1' in set_cookie or '__Host-rota_ui=v1' in set_cookie
        expect(page).to_have_url(re.compile(rf'{re.escape(live_server)}/'))
        assert not csp_violations
    finally:
        context.close()
