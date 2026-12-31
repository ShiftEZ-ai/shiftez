"""The new Schedule's people panel (`?look=new`): what it says of each person before one is chosen, and of the rota after."""
import json
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, route_fetch, sign_in  # noqa: F401
from .test_browser_workbench_schedule import show

pytestmark = pytest.mark.browser


def test_the_panel_says_what_the_save_left_and_offers_one_more(browser, live_server, h):
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        bench = page.locator('.wg-bench')
        page.locator('#schedule-view .wk-grid .pchip.gap[data-shift]').first.click()
        put = bench.get_by_role('button', name=re.compile(r'^Put .* here'))
        expect(put.first).to_be_visible(timeout=30000)
        expect(bench.locator('.wg-pbody')).not_to_have_attribute('aria-busy', 'true')
        expect(bench.get_by_role('rowheader', name=re.compile(r'^Can work this session \d+'))).to_be_visible()
        expect(bench.get_by_role('button', name='How this list is worked out')).to_have_attribute('data-tip', re.compile('Best fit first'))
        # The keyboard hears the hours at the button that chooses.
        put.first.focus()
        page.keyboard.press('End')
        page.keyboard.press('Home')
        expect(page.get_by_role('tooltip')).to_contain_text(re.compile(r'h this week.*h this rota'))
        put.first.click()
        line = bench.locator('.wg-done')
        expect(line).to_contain_text(' added to ', timeout=30000)
        expect(line).to_contain_text(re.compile(r'Every place is filled\. (\d+ must fix left in the rota\.|Rota check passed\.)'), timeout=30000)
        expect(bench.locator('[data-bench-person]').first).to_be_visible()
        line.get_by_role('button', name='Add another person anyway').click()
        expect(bench.get_by_text('Every place is filled, this is one more')).to_be_visible()
        expect(put.first).to_be_visible(timeout=30000)
        expect(line).to_have_count(0)
    finally:
        context.close()


def test_several_warnings_and_a_short_break_are_seen_before_choosing(browser, live_server, h):
    """The server's answer with the facts set: the panel's words for them, and a rule's refusal stays without a Put."""
    from .test_browser_schedule import october
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})

    def facts(route):
        response = route_fetch(route)
        body = response.json()
        rows = (body.get('candidates') or [])[:3]
        if len(rows) < 3:
            return route.fulfill(response=response)
        said = [{'code': f'X{n}', 'severity': 'warning', 'kind': 'RULE', 'message': f'Warning {n}'} for n in range(3)]
        rows[0].update(status='ok', findings=[], rest_before_hours=9)
        rows[1].update(status='warn', findings=said, findings_total=3)
        rows[2].update(status='blocked', findings=[{**said[0], 'severity': 'error', 'message': 'Too little rest'}], findings_total=1)
        route.fulfill(response=response, body=json.dumps({**body, 'candidates': rows}))
    try:
        page.route('**/fill-options*', facts)
        show(page, f"schedule/week/2026-10-14?edit={d['id']}&look=new")
        bench = page.locator('.wg-bench')
        page.locator('#schedule-view .wk-grid .pchip.gap[data-shift]').first.click()
        expect(bench.locator('.wg-short')).to_have_text('Rested 9 h (short)', timeout=30000)
        more = bench.locator('.wg-sub button')
        expect(more).to_have_text(re.compile(r'\+2'))
        more.press('Enter')
        expect(page.get_by_role('dialog', name=re.compile('Warnings'))).to_contain_text('Warning 2')
        page.keyboard.press('Escape')
        stopped = bench.locator('[data-bench-person]').filter(has_text='Too little rest')
        expect(stopped.locator('.wg-stop')).to_have_count(1)
        expect(stopped.locator('.wg-put')).to_have_count(0)
    finally:
        context.close()
