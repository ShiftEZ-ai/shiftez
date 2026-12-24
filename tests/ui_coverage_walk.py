"""The full inventory walk: every page of every role, with each toolbar form, row action and popup opened.

The default run never collects this file (its name has no test_ prefix), because it takes about half an hour of browser
time; there, test_inventory_role_pages opens the same pages without their popups. Name it to run it:

    python -m pytest tests/ui_coverage_walk.py -n auto
    python -m pytest tests/ui_coverage_walk.py -k "[coordinator-"    # one role, after a change to toolbars or row menus

UI_COVERAGE_DIR (ui_coverage.UICoverage) keeps what each case found: names of pages and controls, never values."""
import json
import re

import pytest
from playwright.sync_api import expect

from .test_browser import PAGE_LOAD_MS, browser, reads_settled  # noqa: F401
from .test_browser_operator_role_coverage import PAGES, ROLE_PAGES
from .test_browser_ui_coverage import (  # noqa: F401
    PHONE_WIDTH, ROLE_NAMES, ROW_ITEMS, TOOLBAR, WIDTHS, inventory_server, open_inventory_screen, open_popup, opener_keys,
    snapshot, walk_page, walk_tabs,
)

pytestmark = pytest.mark.browser
ROLE_SCREENS = [(role, key) for role in ROLE_NAMES for key in PAGES if key in ROLE_PAGES[role]]


def walk_popups(browser, page, role):
    """Press each toolbar control and row action. One that says it opens something (aria-haspopup) must do so, and one that
    opens something must say it. These probes are read-only."""
    address = page.url
    current = page.locator('#main').get_attribute('data-loaded-view')
    closed, unsaid = [], []

    def capture():
        snapshot(browser, page, role)
        walk_tabs(page.locator('dialog[open],.popover'), lambda: snapshot(browser, page, role))

    def restore():
        for _ in range(page.evaluate('window.__uiCoverage.popups().length')):
            page.keyboard.press('Escape')
        if page.url != address:
            page.goto(address, wait_until='domcontentloaded')
        if page.evaluate('window.__uiCoverage.popups().length'):
            page.reload(wait_until='domcontentloaded')
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', current)

    for key in opener_keys(page, TOOLBAR):
        if key not in opener_keys(page, TOOLBAR):
            page.reload(wait_until='domcontentloaded')  # e.g. a side panel, which covers the whole page on a phone
            expect(page.locator('#main')).to_have_attribute('data-loaded-view', current)
        said = says_it_opens(page, key, TOOLBAR)
        if not opens(page, key, TOOLBAR):
            if said and not expanded(page, key):
                closed.append(name(key))
            if page.url != address:
                restore()
            continue
        if not said:
            unsaid.append(name(key))
        capture()
        row_items = ROW_ITEMS if page.get_by_role('menu', name='Row actions', exact=True).count() else ''
        children = opener_keys(page, row_items, popup=True)
        restore()
        for child in children:
            if opens(page, key, TOOLBAR):
                said = says_it_opens(page, child, row_items, popup=True)
                if opens(page, child, row_items, popup=True):
                    if not said:
                        unsaid.append(f'{name(key)} > {name(child)}')
                    capture()
                elif said and not expanded(page, child):
                    closed.append(f'{name(key)} > {name(child)}')
            restore()
    where = f"{role}, {page.viewport_size['width']} px, {address.partition('#')[2]}"
    assert not closed, f'{where}: these did not open: {closed}'
    assert not unsaid, f'{where}: these open something without aria-haspopup (formButton, or form: true): {unsaid}'


def says_it_opens(page, key, extra='', popup=False):
    """Whether the control says so when it is reached: a choice field takes its mark with the focus (picker.ts)."""
    return page.evaluate('''([key, extra, popup]) => {
        const ui = window.__uiCoverage, root = popup ? ui.popups().at(-1) : document;
        const find = extra => root && ui.openers(root, extra).find(node => ui.key(node) === key);
        find(extra)?.focus({preventScroll: true});
        return !!find('');
    }''', [key, extra, popup])


def opens(page, key, extra='', popup=False):
    """Press the control: whether a form or menu opened, at once or when the data it asked for had arrived."""
    before = page.evaluate('window.__uiCoverage.popups().length')
    if open_popup(page, key, extra, popup=popup):
        return True
    reads_settled(page)
    return page.evaluate('window.__uiCoverage.popups().length') > before


def expanded(page, key):
    """Whether the control opened its part in place, as a date's calendar does inside a panel."""
    return page.evaluate('''key => [...document.querySelectorAll('[aria-expanded=true]')]
        .some(node => window.__uiCoverage.key(node) === key)''', key)


def name(key):
    return json.loads(key)['name']


def walk_local_tabs(browser, page, role):
    def capture():
        snapshot(browser, page, role)
        walk_popups(browser, page, role)

    capture()
    walk_tabs(page.locator('#main'), capture)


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
