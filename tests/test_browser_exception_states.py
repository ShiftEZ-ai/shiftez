"""An exception says what is true now: Which rule applies? names it in place of the general number, a request whose rule
has changed is not "Waiting", and an approved one past its last day is not "Approved"."""
import re
from datetime import timedelta

import pytest
from playwright.sync_api import expect

from packages.domain.time import now
from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_rule_catalogue import rules_action

pytestmark = pytest.mark.browser
REASON = 'Synthetic exception'


def day(n):
    return (now().date() + timedelta(days=n)).isoformat()


def ask(h, policy, first, last, person=0):
    return h.command('coordinator', 'exception.create', {'policy_id': policy['id'], 'person_id': h.seed['people'][person],
                     'starts_on': first, 'ends_on': last, 'reason': REASON})['record']


def approve(h, exc):
    return h.command('approver', 'exception.approve', {'reason': REASON}, exc['id'], exc['revision'])['record']


def test_which_rule_applies_shows_the_exception_instead_of_the_number(browser, live_server, h):
    policy = h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'day'}, exception=True)
    weekly = h.policy({'kind': 'max_duties', 'maximum': 9}, exception=True)
    for rule in (policy, weekly):
        approve(h, ask(h, rule, day(-1), day(3)))
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'rules')
        opener = page.get_by_role('button', name='Which rule applies?', exact=True)
        opener.click() if opener.count() else rules_action(page, 'Which rule applies?')
        dialog = page.get_by_role('dialog', name='Which rule applies?')
        row = dialog.locator('.which-rule-rows li').filter(has_text=policy['name'])
        dialog.get_by_label('Person', exact=True).select_option(h.seed['people'][0])
        expect(row.locator('.ph-state')).to_have_text('Approved exception')
        expect(row.locator('.rule-num')).to_have_count(0)
        expect(dialog).to_contain_text('1 with an approved exception')
        # Four days never hold a whole week: the week's number still counts, and says so.
        part = dialog.locator('.which-rule-rows li').filter(has_text=weekly['name'])
        expect(part.locator('.rule-num')).to_contain_text('9')
        expect(part.locator('.ph-state')).to_have_text('Exception for part')
        dialog.get_by_label('Person', exact=True).select_option(h.seed['people'][1])
        expect(row.locator('.rule-num')).to_contain_text('3')
        expect(row.locator('.ph-state')).to_have_text('')
    finally:
        context.close()


def test_exceptions_say_when_their_rule_changed_or_their_last_day_passed(browser, live_server, h):
    kept = h.policy({'kind': 'max_duties', 'maximum': 3}, exception=True)
    changed = h.policy({'kind': 'max_duties', 'maximum': 4}, exception=True)
    ask(h, kept, day(-1), day(3), person=0)
    approve(h, ask(h, kept, day(-9), day(-3), person=1))
    ask(h, changed, day(-1), day(3), person=0)
    approve(h, ask(h, changed, day(-1), day(3), person=1))
    h.command('approver', 'policy.retire', {'reason': REASON}, changed['id'], changed['revision'])
    context, page = sign_in(browser, live_server, 'approver')
    try:
        navigate(page, 'rules')
        opener = page.get_by_role('button', name=re.compile('^Exceptions'))
        opener.click() if opener.count() else rules_action(page, re.compile('^Exceptions'))
        panel = page.get_by_role('region', name='Exceptions', exact=True)
        people = {p['id']: p['display_name'] for p in h.get('coordinator', '/api/catalogues')['people']}
        cases = ((kept, 0, 'Waiting for approval'), (kept, 1, 'Expired'), (changed, 0, 'Needs resubmitting'), (changed, 1, 'Rule changed'))
        expect(panel.locator('[data-row]')).to_have_count(4)
        # The list is grouped by status: each row stands under its status's heading.
        grouped = panel.locator('tbody tr').evaluate_all("""rows => {let group = ''; return rows.flatMap(r => {
            if (r.classList.contains('dt-group')) { group = r.querySelector('strong').textContent; return []; }
            return [[group, r.textContent, !!r.querySelector('[aria-label="Approve exception"]')]];});}""")
        for policy, n, said in cases:
            who = people[h.seed['people'][n]]
            assert [(group, can) for group, text, can in grouped if policy['name'] in text and who in text] == [
                (said, said.startswith('Waiting'))], (said, grouped)
    finally:
        context.close()
