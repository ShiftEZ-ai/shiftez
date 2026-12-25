"""The new Rules page names what the server finds in a rule's lines: staffing lines no session can meet together, a safety line
weaker than a broader one, and which line a refused number stands on. Each is said once."""
import json
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, route_fetch  # noqa: F401
from .test_browser_rule_catalogue import flag
from .test_browser_rule_catalogue_v2 import v2_rule
from .test_browser_rules_workbench import opened, workload
from .test_rule_catalogue_api import line, person

pytestmark = pytest.mark.browser


def must(key, value, **more):
    return line(numbers={key: {'value': value, 'level': 'mandatory'}}, **more)


@pytest.mark.parametrize('look', ['new', 'today'])
def test_lines_that_cannot_be_met_are_one_finding_with_both_numbers(browser, live_server, h, look):  # noqa: F811
    flag(h, legacy=False)
    v2_rule(h, 'people_per_session', [must('min', 3), must('max', 2)])
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/people_per_session') if look == 'new' else today(
        browser, live_server, 'rules/attention')
    try:
        said = 'Cannot be met: line 1 at least 3; line 2 at most 2'
        main = page.locator('#main')
        expect(main).to_contain_text(said, ignore_case=True)
        for fix in ('Raise line 2 to at most 3', 'Lower line 1 to at least 2'):
            expect(main.get_by_role('button', name=fix)).to_be_visible()
        if look == 'new':
            expect(page.locator('.wr-settle')).to_have_count(1)
            expect(main).not_to_contain_text('Lines that apply together')
            main.get_by_role('button', name='Raise line 2 to at most 3').click()
            expect(page.locator('.wr-settle')).to_have_count(0)
            expect(page.locator('.topbar').get_by_role('button', name='Propose 1 change')).to_be_visible()
        assert errors == []
    finally:
        context.close()


def today(browser, live_server, route):  # noqa: F811
    from .test_browser import navigate, sign_in
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    navigate(page, route + '?look=today')
    return context, page, errors


def test_a_weaker_safety_line_names_the_line_that_holds(browser, live_server, h):  # noqa: F811
    flag(h, legacy=False)
    v2_rule(h, 'duty_spacing', [must('min', 11), must('min', 8, who=person(h.seed['people'][0]))])
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/duty_spacing')
    try:
        card = page.locator('.wr-settle')
        expect(card).to_have_count(1)
        expect(card).to_contain_text('Weaker than another line')
        expect(card).to_contain_text(re.compile('line 2.*at least 11.*line 1', re.I))
        expect(page.locator('#main')).not_to_contain_text('1 weaker')  # said by the card; the bar counts a draft's findings
        assert errors == []
    finally:
        context.close()


def test_a_refused_number_is_said_with_its_line(browser, live_server, h):  # noqa: F811
    flag(h, legacy=False)
    workload(h)
    why = 'Line {}: change the maximum. It must be less than or equal to 500'

    def refuse(route):
        response = route_fetch(route)
        body = response.json()
        body['issues'] = [{'field': f'rule.catalogue.lines.{n - 1}.numbers.max', 'message': why.format(n)} for n in (1, 3)]
        route.fulfill(response=response, body=json.dumps(body))
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        page.route('**/api/rules/catalogue/workload_limit/check', refuse)
        page.get_by_role('region', name='Everyone', exact=True).locator('.wr-num').click()
        panel = page.locator('.rc-line-panel')
        panel.get_by_label('Maximum', exact=True).fill('7')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        page.get_by_role('button', name='Close panel', exact=True).click()
        expect(page.locator('#main')).to_contain_text('2 lines refused: Lines 1 and 3: change the maximum. It must be less than or equal to 500')
        expect(page.locator('.topbar').get_by_role('button', name='Propose 1 change', exact=True)).to_be_disabled()
        assert errors == []
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
