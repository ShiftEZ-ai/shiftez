"""The review strip and the Publish dialog name rules changed since the approval and rules the check does not use."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_mandatory_rule_after_draft import step
from .test_rule_changes_before_publishing import LIMIT, approved, weekly_limit

pytestmark = pytest.mark.browser


@pytest.mark.both_looks
def test_the_publisher_reads_two_short_lines_and_can_publish(browser, live_server, h):
    rota = approved(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.set_viewport_size({'width': 1440, 'height': 1000})
        navigate(page, f"schedule?edit={rota['id']}")
        strip = page.locator('.review-strip')
        expect(strip).to_be_visible(timeout=30000)
        expect(strip).not_to_contain_text('Rules changed since')
        weekly_limit(h)
        unused = [h.policy({**LIMIT, 'maximum': number}, severity='advisory')['name'] for number in (2, 3, 4, 5, 6)]
        page.reload()
        shown = sorted(unused)[:3]
        lines = ('Rules changed since this rota was approved: Duties per week. A change may not affect this rota.',
                 f"Not in this rota’s check: {', '.join(shown)} and 2 more. To include them, reopen the rota and take in the department changes.")
        for line in lines:
            expect(strip).to_contain_text(line, timeout=30000)
        page.locator('.topbar .planner-bar').get_by_role('button', name='Publish…', exact=True).click()
        dialog = page.get_by_role('dialog', name=f"Publish {rota['name']}")
        for line in lines:
            expect(dialog).to_contain_text(line, timeout=30000)
        # The lines only inform: publishing goes on as before.
        dialog.get_by_role('button', name='Publish', exact=True).click()
        dialog.get_by_role('button', name='Confirm publish?', exact=True).click()
        expect(page.get_by_text('Published · staff are told.')).to_be_visible(timeout=30000)
    finally:
        context.close()


def test_an_approver_is_pointed_to_a_coordinator(browser, live_server, h):
    rota = approved(h)
    rule = h.policy(LIMIT, severity='advisory')
    context, page = sign_in(browser, live_server, 'approver')
    try:
        page.set_viewport_size({'width': 1440, 'height': 1000})
        navigate(page, f"schedule?edit={rota['id']}")
        expect(page.locator('.review-strip')).to_contain_text(
            f"Not in this rota’s check: {rule['name']}. To include it, ask a coordinator to reopen the rota and take in the department changes.", timeout=30000)
    finally:
        context.close()
    step(h, rota, 'publish', status=200)
