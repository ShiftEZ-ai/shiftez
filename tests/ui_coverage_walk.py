"""The full inventory walk: every page of every role, with each toolbar form, row action and popup opened.

The default run never collects this file (its name has no test_ prefix), because it takes about half an hour of browser
time; there, test_inventory_role_pages opens the same pages without their popups. Name it to run it:

    python -m pytest tests/ui_coverage_walk.py -n auto

UI_COVERAGE_DIR (ui_coverage.UICoverage) keeps what each case found: names of pages and controls, never values."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import PAGE_LOAD_MS, browser  # noqa: F401
from .test_browser_operator_role_coverage import PAGES, ROLE_PAGES
from .test_browser_ui_coverage import (  # noqa: F401
    PHONE_WIDTH, ROLE_NAMES, WIDTHS, inventory_server, open_inventory_screen, snapshot, walk_local_tabs, walk_page,
)

pytestmark = pytest.mark.browser
ROLE_SCREENS = [(role, key) for role in ROLE_NAMES for key in PAGES if key in ROLE_PAGES[role]]


@pytest.mark.parametrize('width', WIDTHS)
@pytest.mark.parametrize('role,key', ROLE_SCREENS)
def test_inventory_role_screen_and_controls(browser, inventory_server, role, width, key):
    context, page = open_inventory_screen(browser, inventory_server, role, width, key)
    try:
        walk_page(page, role, key, lambda: walk_local_tabs(browser, page, role))
    finally:
        context.close()


@pytest.mark.parametrize('role,key', ROLE_SCREENS)
def test_inventory_employee_phone_view(browser, inventory_server, role, key):
    context, page = open_inventory_screen(browser, inventory_server, role, PHONE_WIDTH, key, phone_notice=True)
    try:
        main = page.locator('#main')
        expect(main).to_have_attribute('data-loaded-view', re.compile(f'^(?:{key}|desktop-only)$'), timeout=PAGE_LOAD_MS)
        if main.get_attribute('data-loaded-view') == 'desktop-only':
            expect(page.get_by_role('button', name='Continue anyway', exact=True)).to_be_visible()
            snapshot(browser, page, role)
        else:
            walk_local_tabs(browser, page, role)
    finally:
        context.close()
