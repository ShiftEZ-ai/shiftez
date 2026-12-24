"""A published rota whose rules are not all known says so to planners, never to staff (#4324)."""
import os
from pathlib import Path
import re

import pytest
from playwright.sync_api import expect

from apps.api import publication_rules
from packages.contracts.schemas import PUBLISHED_RULES_UNKNOWN
from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


@pytest.mark.parametrize('viewport', [{'width': 1280, 'height': 900}, {'width': 390, 'height': 844}], ids=['desktop', 'phone'])
def test_planners_read_that_some_rules_are_not_known_and_staff_do_not(browser, live_server, h, monkeypatch, viewport):  # noqa: F811
    draft = h.shift(h.workspace())['workspace']
    h.policy({'kind': 'min_rest', 'hours': 10})
    with monkeypatch.context() as earlier:  # As an earlier release publishes: no rules are kept with the rota.
        earlier.setattr(publication_rules, 'keep', lambda *args: None)
        h.publish(draft)

    def look(name, page):
        if folder := os.getenv('PW_SCREENSHOT_DIR'):
            page.screenshot(path=str(Path(folder) / f'rules-{name}-{viewport["width"]}.png'))
    pill = lambda page: page.locator('.health-pill', has_text='Some rules not known')
    context, page = sign_in(browser, live_server, 'coordinator', viewport=viewport)
    try:
        page.goto(live_server + '/#schedule')
        page.get_by_role('button', name='Next week', exact=True).click()
        expect(pill(page)).to_have_attribute('data-ctip', PUBLISHED_RULES_UNKNOWN, timeout=20000)
        look('footer', page)
        # The Fix list judges the published rota anew: the sentence stands beside its verdict, open for reading.
        navigate(page, 'schedule/issues?draft=' + draft['id'])
        gate = page.locator('.fix-gate')
        expect(gate).to_contain_text(PUBLISHED_RULES_UNKNOWN, timeout=20000)
        expect(gate).not_to_have_class(re.compile(r'\bok\b'))
        look('fix-list', page)
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'staff', viewport=viewport)
    try:
        with page.expect_response(lambda reply: '/coverage' in reply.url or '/api/schedule' in reply.url):
            page.goto(live_server + '/#schedule')
        page.get_by_role('button', name='Next week', exact=True).click()
        expect(page.get_by_text(re.compile(r'\b[12] dut'))).to_be_visible(timeout=20000)
        expect(pill(page)).to_have_count(0)
        expect(page.get_by_text(PUBLISHED_RULES_UNKNOWN)).to_have_count(0)
        look('staff', page)
    finally:
        context.close()
