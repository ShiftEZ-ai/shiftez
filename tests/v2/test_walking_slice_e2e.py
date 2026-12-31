"""A small live v2 journey against FastAPI and Chromium."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.test_browser import new_context
from tests.conftest import TEST_PASSWORD

ROOT = Path(__file__).parents[2]
pytest_plugins = ('tests.test_browser',)
pytestmark = pytest.mark.browser


def _assert_clean(page):
    expect(page.locator('[style]')).to_have_count(0)
    expect(page.locator('body')).to_be_visible()
    assert page.evaluate("window.__v2CspViolations || []") == []


def test_live_fastapi_v2_walking_slice(browser, live_server):
    v2 = ROOT / 'apps' / 'web-v2'
    dist_index = v2 / 'dist' / 'index.html'
    npm_bin = shutil.which('npm') or 'npm'
    if not dist_index.exists():
        if not (v2 / 'node_modules').exists():
            subprocess.run([npm_bin, 'ci', '--ignore-scripts'], cwd=v2, check=True)
        subprocess.run([npm_bin, 'run', 'build'], cwd=v2, check=True)
    context = new_context(browser)
    page = context.new_page()
    page.add_init_script(
        "window.__v2CspViolations = []; "
        "window.addEventListener('securitypolicyviolation', "
        "(e) => window.__v2CspViolations.push(e.violatedDirective));"
    )
    try:
        page.goto(f'{live_server}/v2/', wait_until='domcontentloaded')
        expect(page.get_by_role('heading', name='Sign in')).to_be_visible()
        _assert_clean(page)
        page.get_by_label('Email').fill('admin')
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
        page.goto(
            f'{live_server}/v2/#/configuration/locations',
            wait_until='domcontentloaded',
        )
        expect(page.get_by_role('heading', name=re.compile('Locations', re.IGNORECASE))).to_be_visible()
        new_location = page.get_by_role('button', name='New location')
        if new_location.is_enabled():
            new_location.click()
            details_panel = page.locator('aside[data-kind="locations"]')
        else:
            open_buttons = page.get_by_role('button', name='Open')
            assert open_buttons.count() >= 1
            page.locator('tbody button').first.click()
            details_panel = page.locator('aside[data-kind="locations"]')
        expect(details_panel).to_be_visible()
        _assert_clean(page)
        details_panel.get_by_label('Name').fill('Synthetic Ward V2')
        with page.expect_response(
            lambda response: '/api/commands' in response.url
            and 200 <= response.status < 300
        ) as command_response:
            details_panel.get_by_role('button', name='Save').click()
        expect(page.get_by_text('Synthetic Ward V2', exact=True)).to_be_visible()
        _assert_clean(page)
        page.goto(
            f'{live_server}/v2/#/configuration/locations',
            wait_until='domcontentloaded',
        )
        expect(page.get_by_text('Synthetic Ward V2', exact=True)).to_be_visible()
        _assert_clean(page)
        page.get_by_role('button', name='Account').click()
        with page.expect_response(lambda response: '/api/ui-preference' in response.url) as preference_response:
            page.get_by_role('menuitem', name='Switch to classic UI').click()
        set_cookie = preference_response.value.header_value('set-cookie') or ''
        assert 'rota_ui=v1' in set_cookie or '__Host-rota_ui=v1' in set_cookie
        expect(page).to_have_url(re.compile(rf'{re.escape(live_server)}/'))
    finally:
        context.close()
