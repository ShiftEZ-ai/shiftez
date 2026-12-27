"""Needs attention asks once of a stored daily maximum beside a minimum whether any 24 hours was meant (issue 4624): "Yes" puts
the maximum on a line of its own, as a change that is proposed and approved like any other; "No" keeps the calendar day."""
import re
from datetime import date, timedelta

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_rule_catalogue import flag
from .test_browser_rule_catalogue_v2 import line, v2_rule
from .test_browser_rules_database import propose_all

pytestmark = pytest.mark.browser


def workload(h):
    return next(e for e in h.get('coordinator', '/api/rules/catalogue?version=2')['entries'] if e['id'] == 'workload_limit')


@pytest.mark.todays_rules
def test_yes_puts_the_maximum_on_its_own_line_for_approval(browser, live_server, h):
    flag(h, legacy=False)
    today = date.fromisoformat(h.get('coordinator', '/api/rules/catalogue?version=2')['day'])
    v2_rule(h, 'workload_limit', [line({'min': {'value': 0, 'level': 'mandatory'}, 'max': {'value': 8, 'level': 'mandatory'}}, measure='scheduled_hours',
                                       period={'kind': 'rolling', 'days': 1, 'starts_on': str(today), 'ends_on': str(today + timedelta(days=60))})])
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules')
        main = page.locator('#main')
        main.locator('button.dt-saved').click()
        page.get_by_role('menuitemradio', name=re.compile('^Needs attention')).click()
        row = main.locator('tr.rt-issue').filter(has_text='Did you mean any 24 hours?')
        expect(row).to_contain_text('at most 8 counts per calendar day, and a night counts on both days')
        expect(row.get_by_role('button', name=re.compile('^No: keep the calendar day'))).to_be_visible()
        row.get_by_role('button', name='Yes: put the maximum on a line of its own').click()
        expect(page.locator('.app-footer')).to_contain_text('not yet proposed')
        propose_all(page, 'A night counts whole')
        expect(page.locator('.app-footer')).not_to_contain_text('not yet proposed')
    finally:
        context.close()
    stored, asked = workload(h)['rule'], workload(h)['proposed']
    assert [sorted(x['numbers']) for x in stored['definition']['rule']['lines']] == [['max', 'min']]  # in force until somebody approves
    low, high = asked['definition']['rule']['lines']
    assert (sorted(low['numbers']), sorted(high['numbers'])) == (['min'], ['max'])
    assert high['settings']['max_hours'] | {'include_overtime': True} == {'window': 'rolling', 'window_days': 1, 'include_overtime': True}
