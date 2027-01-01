"""A department reader sees only permitted names while staffing and delivery remain complete."""
from email import message_from_bytes, policy

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_schedule import DESKTOP, show
from .test_department_reader_projection import ADDRESS, HIDDEN, mail_targets, shared_duty

pytestmark = pytest.mark.browser


def test_staff_duty_counts_an_outside_person_without_a_card_link(browser, live_server, h):
    outside, _, _, _, shift_id, _ = shared_duty(h)
    context, page = sign_in(browser, live_server, 'staff', DESKTOP)
    try:
        show(page, 'schedule/week/2026-10-04')
        page.locator(f'.pchip:not(.gap)[data-shift="{shift_id}"]').first.click()
        panel = page.locator('.dock-panel')
        expect(panel.get_by_text('1 person from another department', exact=True)).to_be_visible()
        expect(panel).not_to_contain_text(HIDDEN)
        expect(panel.locator(f'[data-person="{outside}"]')).to_have_count(0)
        expect(panel.locator('.wk-people').get_by_role('button')).to_have_count(2)
    finally:
        context.close()


def test_announcement_preview_hides_outside_address_but_the_draft_reaches_it(browser, live_server, h, tmp_path):
    mail_targets(h, 'content')
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'configuration/announcements')
        line = page.locator('.config-pane tbody tr').filter(has_text='Synthetic email heading')
        line.locator('[aria-haspopup=menu]').first.click()
        page.get_by_role('menuitem', name='Email and draft').click()
        panel = page.get_by_role('region', name='Email: Synthetic email heading')
        expect(panel).to_contain_text('bound@example.test')
        expect(panel).to_contain_text('work@example.test')
        expect(panel).not_to_contain_text(ADDRESS)
        expect(panel).not_to_contain_text(HIDDEN)
        with page.expect_download() as downloaded:
            panel.get_by_role('button', name='Download draft').click()
        saved = tmp_path / 'announcement.eml'
        downloaded.value.save_as(saved)
        draft = message_from_bytes(saved.read_bytes(), policy=policy.default)
        assert {a.addr_spec for a in draft['Bcc'].addresses} == {'bound@example.test', 'work@example.test', ADDRESS}
    finally:
        context.close()
