"""The new Rules page while someone else changes the same rule: an unsent change is never lost, and never sent unseen."""
import copy
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate  # noqa: F401
from .test_browser_rule_catalogue import flag
from .test_browser_rules_workbench import opened, view, workload

pytestmark = pytest.mark.browser


def side(page):
    return page.get_by_role('navigation', name='Rules', exact=True)


def turn_off(page):
    page.get_by_role('switch', name=re.compile('^Workload limit')).first.click()
    expect(page.get_by_role('button', name=re.compile('^Propose 1 change'))).to_be_enabled()


def replaced(h):
    """The rule's first number becomes 7, proposed and approved by two other people."""
    entry = next(e for e in h.get('admin', '/api/rules/catalogue?version=2')['entries'] if e['id'] == 'workload_limit')
    lines = copy.deepcopy(entry['rule']['definition']['rule']['lines'])
    lines[0]['numbers']['max']['value'] = 7
    pending = h.command('admin', 'rule.propose', {
        'catalogue_id': 'workload_limit', 'expected_policy_id': entry['rule']['id'], 'expected_revision': entry['rule']['revision'],
        'lines': lines, 'acknowledged_overlaps': [x['id'] for x in lines], 'reason': 'Reviewed replacement'})['record']
    h.command('approver', 'policy.activate', {'reason': 'Approved replacement'}, pending['id'], pending['revision'])


@pytest.mark.parametrize('step', ['another rule', 'another view', 'propose'])
def test_a_rule_changed_by_someone_else_is_read_again_and_the_unsent_change_kept_to_compare(browser, live_server, h, step):
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        turn_off(page)
        replaced(h)
        said = page.locator('#main .notice.warning').filter(has_text='Workload limit changed while you were editing')
        if step == 'another rule':
            side(page).get_by_role('button', name=re.compile('^Days in a row,')).click()
        elif step == 'another view':
            view(page, 'Table')
        else:
            page.get_by_role('button', name=re.compile('^Propose 1 change')).click()
            dialog = page.get_by_role('dialog')
            dialog.get_by_label(re.compile('^Reason')).fill('My own change')
            dialog.get_by_role('button', name='Propose', exact=True).click()
            expect(dialog.get_by_text(re.compile('changed since you opened it'))).to_be_visible()
            dialog.get_by_role('button', name='Cancel', exact=True).click()
            dialog.get_by_role('button', name='Discard changes', exact=True).click()
        expect(said).to_have_count(1)
        expect(said).to_contain_text('Your unsent change is kept to compare; it is not in the rule.')
        if step != 'another view':
            side(page).get_by_role('button', name=re.compile('^Workload limit,')).click()
            expect(page.locator('.wr-card').first).to_contain_text('7')
        # Said once, also on the rule it is about.
        expect(said).to_have_count(1)
        assert errors == []
    finally:
        context.close()


def test_a_step_without_news_keeps_the_page_and_the_change(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        turn_off(page)
        page.locator('.wr').evaluate("n => { n.dataset.same = '1'; }")
        with page.expect_response(re.compile('/api/rules/catalogue')) as reply:
            side(page).get_by_role('button', name=re.compile('^Days in a row,')).click()
        assert reply.value.status in (200, 304), reply.value.status  # 304: nothing changed since the last read
        expect(page.locator('.wr-head h2')).to_have_text('Days in a row')
        expect(page.locator('.wr[data-same]')).to_have_count(1)
        expect(page.get_by_role('button', name=re.compile('^Propose 1 change'))).to_be_enabled()
        assert errors == []
    finally:
        context.close()


def test_closing_the_right_side_keeps_the_keyboard_on_the_page(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        page.locator('.wr-side').get_by_role('button', name='Close', exact=True).press('Enter')
        expect(page.locator('.wr-side')).to_be_hidden()
        expect(page.locator('.wr-bar').get_by_role('button', name='Which rule applies?', exact=True)).to_be_focused()
        assert errors == []
    finally:
        context.close()


def test_an_address_of_no_rule_says_so_and_the_page_goes_on(browser, live_server, h):
    flag(h, legacy=False)
    workload(h)
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules/workload_limit')
    try:
        navigate(page, 'rules/no_such_rule')
        expect(page.get_by_text('This rule is not available. Choose one from Rules.', exact=True)).to_be_visible()
        navigate(page, 'rules')
        expect(side(page)).to_be_visible()
        assert errors == []
    finally:
        context.close()


def test_older_rules_waiting_to_be_simplified_are_said_above_the_list_until_it_is_proposed(browser, live_server, h):
    flag(h, legacy=False)
    h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    context, page, errors = opened(browser, live_server, 'coordinator', 'rules')
    try:
        offer = page.locator('#main').get_by_role('button', name='Simplify rules…', exact=True)
        offer.click()
        panel = page.locator('.rs-panel')
        panel.get_by_role('button', name='Propose', exact=True).click()
        dialog = page.get_by_role('dialog').last
        dialog.get_by_label(re.compile('^Reason')).fill('One rule per idea')
        dialog.get_by_role('button', name='Propose', exact=True).click()
        expect(page.locator('#toast-tray')).to_contain_text('Proposed')
        expect(page.locator('.wr-item').first).to_be_visible()
        expect(offer).to_have_count(0)
        assert errors == []
    finally:
        context.close()
