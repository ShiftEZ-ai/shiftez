"""A staff duty still counts a colleague who left the department after publication."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_browser_schedule import DESKTOP, show
from .test_department_reader_projection import HIDDEN, shared_duty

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
