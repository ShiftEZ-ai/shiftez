"""Resolve issues › Exception…: the window opens with the whole period the limit counts, and sends nothing shorter."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_rules_workbench import cap
from .test_exception_covers_the_period import rule_with_lines

pytestmark = pytest.mark.browser


def over_the_week(h):
    """Five duties in the week of 4 October for one person, and a rule with lines that allows three."""
    rule_with_lines(h, 'workload_limit', [cap(3)])
    w = h.workspace(start='2026-10-04', end='2026-10-18')
    for day in ('05', '06', '07', '08', '09'):
        w = h.shift(w, f'2026-10-{day}T08:00:00+02:00', f'2026-10-{day}T16:00:00+02:00')['workspace']
    return h.lifecycle(w, 'validate')['workspace']


def ask(page, w):
    navigate(page, f'schedule/issues?draft={w["id"]}&view=checks')
    page.locator('#main').get_by_role('button', name='Exception…', exact=True).first.click()
    return page.get_by_role('dialog')


def test_an_exception_opens_with_the_whole_week_and_sends_nothing_shorter(browser, live_server, h):  # noqa: F811
    w = over_the_week(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        dialog = ask(page, w)
        expect(dialog.locator('.exception-days')).to_contain_text(re.compile(r'\d+–\d+ Oct 2026, the whole week'))
        first, last = dialog.get_by_label('Exception starts', exact=True), dialog.get_by_label('Exception ends (included)', exact=True)
        whole, send = last.input_value(), dialog.get_by_role('button', name='Request exception', exact=True)
        dialog.get_by_label('Exception reason', exact=True).fill('Synthetic cover for a busy week')
        expect(send).to_be_enabled()
        last.fill(first.input_value())
        last.press('Tab')
        expect(send).to_be_disabled()
        expect(dialog.locator('.why-unavailable')).to_have_text(re.compile('^These days do not cover .*, the whole week: the problem would stay.$'))
        last.fill(whole)
        last.press('Tab')
        send.click()
        expect(dialog).to_have_count(0)
        [asked] = h.get('coordinator', '/api/catalogues')['exceptions']
        assert (asked['starts_on'], asked['ends_on']) == ('2026-10-04', '2026-10-11') and asked['person_id'] == h.seed['people'][0]
    finally:
        context.close()
