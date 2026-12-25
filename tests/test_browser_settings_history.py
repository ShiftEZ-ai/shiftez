"""One settings history: opened on a settings page it holds that page's changes, one step from all of them; nothing is
undone while the page holds unsaved edits."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401

pytestmark = pytest.mark.browser
DESKTOP = {'width': 1440, 'height': 900}
SWAPS, NIGHTS = 'Fewer offers at once', 'Quiet for the pilot'


def saves(h):
    from .test_browser_pwa import policy
    from .test_settings_history import save
    save(h, reason='An earlier save to compare with', swap_open_offer_cap=20)
    save(h, reason=SWAPS, swap_open_offer_cap=12, swap_offer_window_days=5)
    policy(h)
    policy(h, revision=2, push_enabled=False, reason=NIGHTS)


def test_a_page_opens_its_own_changes_and_all_of_them(browser, live_server, h):
    saves(h)
    context, page = sign_in(browser, live_server, 'admin', DESKTOP, route='configuration/swaps')
    try:
        page.locator('.config-pane').get_by_role('button', name='History', exact=True).click()
        history = page.get_by_role('region', name='Settings history')
        row = history.locator('.sh-item').first
        expect(row).to_contain_text(SWAPS)
        expect(history).not_to_contain_text(NIGHTS)
        opener = row.locator('.sh-row')
        opener.click()
        expect(opener).to_have_attribute('aria-expanded', 'true')
        expect(row.locator('.sh-list dt')).to_have_count(2)
        # These settings never had an undo of their own.
        expect(row.get_by_role('button', name='Undo this change', exact=True)).to_have_count(0)
        history.get_by_role('radio', name='All settings', exact=True).click()
        expect(history.locator('.sh-item').first).to_contain_text(NIGHTS)
        expect(history.locator('.sh-item').first).to_contain_text('Notifications')
        expect(history.locator('.sh-item').filter(has_text=SWAPS)).to_be_visible()
    finally:
        context.close()


def test_unsaved_edits_hold_undo_back(browser, live_server, h):
    saves(h)
    context, page = sign_in(browser, live_server, 'admin', DESKTOP, route='configuration/notifications')
    try:
        pane = page.locator('.config-pane')
        pane.locator('.lvl-card:not(.on)').first.click()
        pane.get_by_role('button', name='History', exact=True).click()
        undo = page.get_by_role('region', name='Settings history').get_by_role('button', name='Undo this change', exact=True)
        undo.click()
        expect(page.locator('.toast').filter(has_text='Save or discard your changes first.')).to_be_visible()
        expect(page.get_by_role('dialog', name='Undo this change')).to_have_count(0)
        # Discarded: the same press now asks why, and the list shows the undo as the newest change.
        page.get_by_role('button', name='Discard', exact=True).click()
        page.get_by_role('button', name='Discard?', exact=True).click()
        expect(page.get_by_role('button', name='Discard', exact=True)).to_have_count(0)  # the save bar has gone: nothing is unsaved
        undo.click()
        confirm = page.get_by_role('dialog', name='Undo this change')
        confirm.get_by_label('Reason').fill('Alerts back on')
        confirm.get_by_role('button', name='Undo', exact=True).click()
        expect(page.locator('.sh-item').first).to_contain_text('Alerts back on')
    finally:
        context.close()


# Every settings page whose saves the history lists, by who opens it: a page that had a History button keeps it.
PAGES = {
    'admin': ('auto_schedule', 'swaps', 'approvals-and-bulk-changes', 'reminders', 'department', 'ai-and-agents', 'names',
              'times-of-day', 'page-display', 'sign-in-sessions', 'scheduling-groups', 'notifications'),
    'operator': ('name-and-logo', 'sign-in', 'integrations', 'ai-provider'),
}


@pytest.mark.parametrize('role', PAGES)
def test_every_settings_page_has_its_history(browser, live_server, h, role):
    from .test_browser_score_check import score_checking
    score_checking(h, True)  # the AI provider page is there only while score checking is on
    context, page = sign_in(browser, live_server, role, DESKTOP, route=f'configuration/{PAGES[role][0]}')
    try:
        for address in PAGES[role]:
            navigate(page, f'configuration/{address}')
            page.locator('.config-pane').get_by_role('button', name='History', exact=True).click()
            history = page.get_by_role('region', name='Settings history')
            expect(history.locator('.sh-item').or_(history.get_by_text('No changes yet.')).first).to_be_visible()
            page.keyboard.press('Escape')
            expect(history).to_have_count(0)
    finally:
        context.close()


def test_beside_the_history_on_a_narrow_page_the_menu_is_one_closed_row(browser, live_server, h):
    saves(h)
    context, page = sign_in(browser, live_server, 'admin', {'width': 1100, 'height': 800}, route='configuration/notifications')
    try:
        row, menu = page.locator('.config-here'), page.get_by_role('navigation', name='Configuration sections')
        expect(menu).to_be_visible()
        expect(row).to_be_hidden()  # there is room for the menu at the side
        page.locator('.config-pane').get_by_role('button', name='History', exact=True).click()
        row = page.get_by_role('button', name='Settings menu: Messages & alerts › Notifications', exact=True)
        expect(row).to_have_attribute('aria-expanded', 'false')
        expect(menu).to_be_hidden()
        row.press('Enter')
        expect(row).to_have_attribute('aria-expanded', 'true')
        expect(menu.get_by_role('button', name='Notifications', exact=True)).to_have_attribute('aria-current', 'page')
        row.press('Escape')
        expect(menu).to_be_hidden()
        expect(page.get_by_role('region', name='Settings history')).to_be_visible()  # Escape closed the menu only
        row.click()
        menu.get_by_role('button', name='Reminders & alerts', exact=True).click()
        expect(page.locator('.config-pane[data-kind=reminders]')).to_be_visible()
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    finally:
        context.close()
