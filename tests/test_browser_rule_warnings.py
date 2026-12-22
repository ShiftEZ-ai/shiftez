"""Two mandatory lines no session can meet together: said beside both lines and in Needs attention, each one press away,
and never in the way of saving. The field is added to the server's own answers, as it will send it."""
import json
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, route_fetch  # noqa: F401
from .test_browser_rule_catalogue import flag, line
from .test_browser_rule_catalogue_v2 import v2_rule
from .test_browser_rules_in_words import in_words, item

pytestmark = pytest.mark.browser
WHY = 'line 1 needs at least 3 people, and line 2 allows at most 2 people, for the same sessions'


def test_a_contradictory_pair_is_said_beside_both_lines_and_blocks_nothing(browser, live_server, h):
    flag(h, legacy=False)
    least, most = line({'min': {'value': 3, 'level': 'mandatory'}}), line({'max': {'value': 2, 'level': 'mandatory'}})
    rule = v2_rule(h, 'people_per_session', [least, most])
    pair = {'kind': 'cannot_be_met', 'lines': [0, 1], 'line_ids': [least['id'], most['id']], 'need': 3, 'limit': 2, 'first_day': '2026-10-05',
            'message': f'Lines 1 and 2 cannot both be met: {WHY}. Change one of them.'}
    context, page = in_words(browser, live_server)

    def catalogue(route):
        reply = route_fetch(route)
        route.fulfill(response=reply, json={**reply.json(), 'impossible': [{**pair, 'rule_id': rule['id'], 'catalogue_id': 'people_per_session'}]})

    def checked(route):
        reply, sent = route_fetch(route), route.request.post_data_json
        numbers = [next(iter(x['numbers'].items())) for x in sent['lines']]
        still = len(numbers) > 1 and numbers[0][1]['value'] > numbers[1][1]['value']
        route.fulfill(response=reply, json={**reply.json(), 'impossible': [pair] if still else []})

    def detail(route):  # the rule's page reads the same check with it
        reply = route_fetch(route)
        body = reply.json()
        route.fulfill(response=reply, json={**body, 'check': body['check'] and {**body['check'], 'impossible': [pair]}})

    try:
        page.route(re.compile(r'.*/api/rules/catalogue(\?.*)?$'), catalogue)
        page.route(re.compile(r'.*/api/rules/catalogue/people_per_session/detail(\?.*)?$'), detail)
        page.route('**/api/rules/catalogue/people_per_session/check', checked)
        navigate(page, 'rules')
        row = item(page, 'people_per_session')
        expect(row.locator('.rt-off')).to_have_count(0)  # both lines still apply
        row.locator('.rt-toggle').click()
        for x in (least, most):
            expect(row.locator(f'li[data-line="{x["id"]}"]')).to_contain_text('Cannot both be met')
        page.get_by_role('button', name=re.compile(r'^Needs attention \d+$')).click()
        issue = page.locator('.rt-issue').filter(has_text='cannot both be met')
        expect(issue).to_contain_text(WHY)
        # Long as it is, the reason wraps in its own column and never runs under the buttons.
        assert issue.evaluate("""x => {const t = x.querySelector('.rt-what-text'), next = t.closest('td').nextElementSibling;
            return t.getBoundingClientRect().right <= next.getBoundingClientRect().left + 1;}""")
        expect(issue.locator('input[type=checkbox]')).to_have_count(0)  # nothing to wave away: only a change ends it
        issue.get_by_role('button', name='Open People per session, line 2').click()
        expect(page).to_have_url(re.compile(f'#rules/people_per_session/{most["id"]}$'))
        panel = page.locator('.rc-line-panel')
        expect(panel).to_contain_text(WHY)
        # Any maximum below 3 still cannot be met, and can still be kept and proposed.
        panel.get_by_label('Maximum', exact=True).fill('1')
        expect(panel).to_contain_text(WHY)
        panel.get_by_role('button', name='Propose…', exact=True).click()
        confirm = page.get_by_role('dialog', name='Propose 1 change to People per session')
        confirm.get_by_role('textbox').fill('Synthetic staffing')
        sent = []
        page.on('request', lambda r: sent.append(json.loads(r.post_data)) if r.method == 'POST' and r.url.endswith('/api/commands') else None)
        confirm.get_by_role('button', name='Propose', exact=True).click()
        expect(page.locator('.rc-waiting')).to_be_visible()
        assert any(x.get('kind') == 'rule.propose' for x in sent)
    finally:
        context.close()


def test_a_refused_proposal_opens_its_line_at_the_field(browser, live_server, h):
    flag(h, legacy=False)
    first, second = line({'min': {'value': 1, 'level': 'mandatory'}}), line({'max': {'value': 4, 'level': 'mandatory'}})
    v2_rule(h, 'people_per_session', [first, second])
    said = 'Line 2: change the maximum. It must be less than or equal to 500'
    context, page = in_words(browser, live_server)

    def refuse(route):
        if route.request.post_data_json.get('kind') != 'rule.propose':
            return route.fallback()
        route.fulfill(status=422, json={'error': {'code': 'VALIDATION_ERROR', 'message': said, 'details': [
            {'field': 'rule.catalogue.lines.1.numbers.max', 'code': 'less_than_equal', 'lines': [1], 'line_ids': [second['id']], 'message': said}]}, 'correlation_id': 'synthetic'})

    try:
        navigate(page, f'rules/people_per_session/{first["id"]}')
        panel = page.locator('.rc-line-panel')
        panel.get_by_label('Minimum', exact=True).fill('2')
        page.route('**/api/commands', refuse)
        panel.get_by_role('button', name='Propose…', exact=True).click()
        confirm = page.get_by_role('dialog', name='Propose 1 change to People per session')
        confirm.get_by_role('textbox').fill('Synthetic staffing')
        confirm.get_by_role('button', name='Propose', exact=True).click()
        expect(panel).to_contain_text('Line 2 of 2')
        field = panel.locator('[data-number=max]')
        expect(field.get_by_role('alert')).to_have_text(said)
        expect(field.get_by_label('Maximum', exact=True)).to_be_focused()
        expect(field).to_be_in_viewport()
    finally:
        context.close()
