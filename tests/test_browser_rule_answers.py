"""The three questions a coordinator brings to Rules, each answered on the page: what are our rules about nights, why
can't I put this person here, and what changes if I alter this number. Nothing is stored by asking."""
import copy
import re

import pytest
from playwright.sync_api import expect

from .browser_seed import seeded
from .test_browser import browser, live_server, navigate  # noqa: F401
from .test_browser_rule_catalogue import flag, line
from .test_browser_rule_catalogue_v2 import v2_rule
from .test_browser_rules_in_words import WEEK, in_words, item, named, stored, who

pytestmark = pytest.mark.browser
DAY = '2026-10-05'


@seeded
def department(h):
    """A night duty and a morning one: a limit for nights, one only a note calls nights, one for every duty, one for mornings."""
    flag(h, legacy=False)
    night, morning = (h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01', 'definition': {'requirements': [{'minimum': 1}]}})['record']['id']
                      for name in ('Night cover', 'Morning clinic'))
    lines = [line({'max': {'value': 5, 'level': 'mandatory'}}, **WEEK),
             line({'max': {'value': 2, 'level': 'mandatory'}}, where=who('assignment_type_ids', night), **WEEK),
             line({'max': {'value': 4, 'level': 'mandatory'}}, where=who('assignment_type_ids', morning), **WEEK)]
    v2_rule(h, 'workload_limit', lines)
    v2_rule(h, 'duty_spacing', [line({'min': {'value': 11, 'level': 'mandatory'}})])
    v2_rule(h, 'days_off_together', [line({'min': {'value': 2, 'level': 'medium'}}, note='After nights')])
    return [row['id'] for row in lines]


def search(page, words):
    page.get_by_role('searchbox', name='Search rules').fill(words)


def test_what_are_our_rules_about_nights(browser, live_server, h):
    everyone, nights, mornings = department(h)
    person = named(h, 'people', h.seed['people'][0])
    context, page = in_words(browser, live_server)
    try:
        navigate(page, 'rules')
        search(page, 'What are our rules about nights?')
        answer = page.get_by_role('group', name='Answer')
        expect(answer).to_contain_text('2 lines in 2 rules say “nights”')
        # The same short rows, the word marked in the group it names; opened, in the sentence.
        expect(item(page, 'workload_limit').locator('.rg-step mark')).to_have_text(['Night'])
        item(page, 'workload_limit').locator('.rt-toggle').click()
        expect(page.locator(f'#main li[data-line="{nights}"] mark')).to_have_text(['Night'])
        expect(page.locator(f'#main li[data-line="{mornings}"]')).to_have_count(0)
        # What only a note says comes last, under its own heading.
        expect(page.locator('#main .rt-qhead h3').last).to_have_text('Only in a note')
        # A line that names no duty covers nights too; one for mornings is counted, never left out in silence.
        expect(answer).to_contain_text('3 for every clinic')
        expect(answer).to_contain_text('1 about something else')
        answer.get_by_role('button', name='Show the 3 lines for every clinic and duty').click()
        expect(page.locator(f'#main li[data-line="{everyone}"]')).to_be_visible()
        expect(item(page, 'duty_spacing')).to_be_visible()
        expect(page.locator(f'#main li[data-line="{mornings}"]')).to_have_count(0)
        # A person's name leads to what applies to them.
        search(page, person)
        page.get_by_role('group', name='Answer').get_by_role('button', name=person).click()
        dialog = page.get_by_role('dialog', name='Which rule applies?')
        expect(dialog.locator('.which-rule-rows')).to_contain_text(f'Must hold for {person}')
    finally:
        context.close()


def test_why_cant_i_put_this_person_here(browser, live_server, h):
    department(h)
    a, b = h.seed['people'][:2]
    w = h.shift(h.workspace('Answers draft'), '2026-10-04T12:00:00+02:00', '2026-10-04T23:00:00+02:00', people=[a])['workspace']
    w = h.shift(w, f'{DAY}T06:00:00+02:00', f'{DAY}T10:00:00+02:00', people=[b])['workspace']
    # And one at a clinic nobody is set up for: not eligible, which is most of a real day.
    h.seed['services'].append(h.configure('services', {'name': 'Unstaffed clinic', 'starts_on': '2020-01-01'})['record']['id'])
    h.shift(w, f'{DAY}T13:00:00+02:00', f'{DAY}T17:00:00+02:00', people=[], service=-1)
    person = named(h, 'people', a)
    context, page = in_words(browser, live_server)
    sent = []
    page.on('request', lambda r: sent.append(r) if r.method == 'POST' and '/api/planner/why' in r.url else None)
    try:
        navigate(page, 'rules')
        page.locator('.topbar').get_by_role('button', name='Which rule applies?', exact=True).click()
        dialog = page.get_by_role('dialog', name='Which rule applies?')
        dialog.get_by_label('Day', exact=True).fill(DAY)
        dialog.get_by_label('Person', exact=True).select_option(a, force=True)
        rows = dialog.locator('.which-rule-rows')
        expect(rows).to_contain_text('Everyone: at least 11 hours’ rest between duties')  # the line's own sentence, at once
        expect(rows).to_contain_text('Night cover')
        assert not sent  # the whole rota is read only when asked
        # A check that cannot be made says so, with a way to ask again; it never reads as "no problem".
        page.route('**/api/planner/why', lambda route: route.abort())
        dialog.get_by_role('button', name='Check the day').click()
        check = dialog.locator('.ra-check')
        expect(check.locator('.read-failed')).to_be_visible()
        expect(check).not_to_contain_text('can work')
        page.unroute('**/api/planner/why')
        check.get_by_role('button', name=re.compile('^(Retry|Try again)')).click()
        expect(check).to_contain_text(f'{person} can’t be put on any other session')
        # Every session of the day is in the answer: the counts add up, and each leads to its sessions.
        tally = check.get_by_role('list', name='Every session that day')
        expect(tally.get_by_role('listitem')).to_have_text(['1 stopped by a rule', '1 not eligible'])
        away = check.locator('.ra-group[data-group=not_eligible]')
        expect(away.locator('.ra-session')).to_be_hidden()
        tally.get_by_role('button', name='1 not eligible').click()
        expect(away.locator('.ra-session')).to_contain_text('13:00–17:00')
        expect(away.locator('.ra-session')).to_be_visible()
        expect(away.locator('summary')).to_be_focused()
        blocked = check.locator('.ra-group').filter(has_text='A mandatory rule stops them')
        expect(blocked).to_contain_text('06:00–10:00')
        expect(blocked).to_contain_text(re.compile(r'Rest between duties: .*11'))  # the rule, and how far off it is
        blocked.get_by_role('button', name='Rest between duties').click()
        expect(page).to_have_url(re.compile('#rules/duty_spacing$'))
    finally:
        context.close()


def test_what_changes_if_i_alter_this_number(browser, live_server, h):
    everyone, *_ = department(h)
    before = copy.deepcopy(stored(h, 'workload_limit'))
    context, page = in_words(browser, live_server)
    try:
        navigate(page, f'rules/workload_limit/{everyone}')
        panel = page.locator('.rc-line-panel')
        says = panel.locator('.rc-says')
        expect(says).to_contain_text('at most 5 duties')
        expect(says.get_by_text('In force now')).to_be_hidden()
        panel.get_by_label('Maximum', exact=True).fill('3')
        # Before and after, the number set apart in both, and what it does to the rotas being planned: said even when nothing.
        # In one sentence: the number in force struck out, the new one beside it.
        expect(says).to_contain_text(re.compile(r'at most In force now: 5 3 duties'))
        expect(says.locator('del.rc-was-word')).to_be_visible()
        expect(says.locator('mark.rc-now-word')).to_have_text(['3'])
        expect(says).to_contain_text(re.compile(r'Reaches \d+ (person|people)'))
        expect(says).to_contain_text('No rota being planned overlaps its dates.')
        panel.get_by_label('Maximum', exact=True).fill('5')
        expect(says.locator('.rc-was-word')).to_have_count(0)
        assert stored(h, 'workload_limit') == before
    finally:
        context.close()
