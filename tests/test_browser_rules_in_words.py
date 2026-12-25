"""The Rules page in words (DESIGN.md, Rules): a coordinator reads the rules, adds one, adds an exception, an approver
decides on a before and after, and anyone finds which rule applies; opening or keeping a complex rule changes nothing; a
safety rule has no weaker choice; old addresses still open."""
import copy
import re

import pytest
from playwright.sync_api import expect

from .browser_seed import seeded
from .test_browser import browser, expect_loaded, live_server, navigate, sign_in  # noqa: F401
from .test_browser_rule_catalogue import bar_action, flag, line, selection
from .test_browser_rule_catalogue_v2 import v2_rule

pytestmark = pytest.mark.browser
WEEK = {'measure': 'duties', 'period': {'kind': 'calendar_week'}}
SHARED = ('numbers', 'who', 'where', 'weekdays', 'start_time', 'end_time', 'settings', 'starts_on', 'ends_on', 'note')


def named(h, catalogue, ident):
    row = next(r for r in h.get('coordinator', '/api/catalogues')[catalogue] if r['id'] == ident)
    return row.get('name') or row['display_name']


def who(field, *values):
    return {'match': 'all', 'conditions': [{'field': field, 'op': 'any', 'values': list(values)}]}


@seeded
def department(h):
    """Everyone › a rank › one of its people on Workload limit, the usual rest, and a preference."""
    flag(h, legacy=False)
    person = h.seed['people'][0]
    lines = [line({'max': {'value': 5, 'level': 'mandatory'}}, **WEEK),
             line({'max': {'value': 4, 'level': 'mandatory'}}, who=who('category_ids', h.seed['category']), **WEEK),
             line({'max': {'value': 2, 'level': 'mandatory'}}, who=who('person_ids', person), **WEEK)]
    v2_rule(h, 'workload_limit', lines)
    v2_rule(h, 'duty_spacing', [line({'min': {'value': 11, 'level': 'mandatory'}})])
    v2_rule(h, 'days_off_together', [line({'min': {'value': 2, 'level': 'medium'}})])
    return [row['id'] for row in lines]


def in_words(browser, live_server, role='coordinator'):
    return sign_in(browser, live_server, role, rule_words=True)


def item(page, rule):
    return page.locator(f'#main li.rt-item[data-rule="{rule}"]')


def stored(h, rule):
    entry = next(e for e in h.get('coordinator', '/api/rules/catalogue?version=2&include_hidden=true')['entries'] if e['id'] == rule)
    return entry['rule'], entry['proposed']


def test_the_list_answers_what_our_rules_are_without_opening_one(browser, live_server, h):
    department(h)
    rank, person = named(h, 'categories', h.seed['category']), named(h, 'people', h.seed['people'][0])
    context, page = in_words(browser, live_server)
    try:
        navigate(page, 'rules')
        rest, workload = item(page, 'duty_spacing'), item(page, 'workload_limit')
        # Scanned: each number once with who has it, tight to loose, a lock for safety, a round outline and a word for a preference.
        expect(rest.locator('.rg-step')).to_have_text(re.compile(r'^≥ 11\s*h\s*everyone$'))
        expect(rest.get_by_role('img', name=re.compile('^Safety · always mandatory'))).to_be_visible()
        expect(item(page, 'days_off_together').locator('.is-pref')).to_have_count(1)
        expect(workload.locator('.rg-step')).to_have_text([re.compile(rf'^≤ {number}\s*{re.escape(who)}$') for number, who in ((2, person), (4, rank), (5, 'everyone'))])
        expect(workload.locator('.rg-unit')).to_have_text('/ week')  # the unit they share, said once
        expect(workload.locator('.rs-text')).to_have_count(0)
        # The sentences are the row's name, and what it opens to: the exceptions under the line each one changes.
        expect(rest.locator('.rt-toggle')).to_have_accessible_name(re.compile('Everyone: at least 11 hours’ rest between duties'))
        workload.locator('.rt-toggle').click()
        expect(workload.locator('.rs-text')).to_have_text(['Everyone: at most 5 duties per calendar week', f'Except {rank}: at most 4 duties per calendar week',
                                                         f'Except {person}: at most 2 duties per calendar week'])
        workload.locator('.rt-toggle').click()
        page.get_by_role('button', name=re.compile(r'^Safety \d+$')).click()
        expect(page.get_by_role('button', name=re.compile(r'^Safety \d+$'))).to_have_attribute('aria-pressed', 'true')
        expect(rest).to_be_visible()
        expect(item(page, 'days_off_together')).to_have_count(0)
        # One primary action, and nothing to propose is not offered.
        header = page.locator('.topbar')
        assert header.locator('.button.primary:visible').all_inner_texts() == ['Add rule']
        # Search reads the sentences.
        page.get_by_role('button', name=re.compile(r'^All rules \d+$')).click()
        page.get_by_role('searchbox', name='Search rules').fill('rest between duties')
        expect(page.locator('#main li.rt-item')).to_have_count(1)
    finally:
        context.close()


def test_a_rule_is_added_by_what_it_controls_and_proposed_in_one_step(browser, live_server, h):
    department(h)
    context, page = in_words(browser, live_server)
    try:
        navigate(page, 'rules')
        page.locator('.topbar').get_by_role('button', name='Add rule', exact=True).click()
        chooser = page.get_by_role('region', name='What do you want to control?')
        chooser.get_by_role('searchbox', name='Search kinds of rule').fill('weekends in a row')
        choice = chooser.locator('.rs-choice')
        expect(choice).to_have_count(1)
        expect(choice).to_contain_text('Everyone: at most 1 weekend in a row')
        page.keyboard.press('Enter')
        panel = page.locator('.rc-line-panel')
        says = panel.locator('.rc-says-text')
        expect(says).to_have_text('Everyone: at most 1 weekend in a row (mandatory).')
        panel.get_by_role('spinbutton', name='Maximum').fill('2')
        expect(says).to_have_text('Everyone: at most 2 weekends in a row (mandatory).')
        # Who it reaches stays beside the sentence.
        expect(panel.locator('.rc-live .rc-says-reach')).to_contain_text('people')
        panel.get_by_role('button', name='Propose…', exact=True).click()
        confirm = page.get_by_role('dialog', name='Propose 2 changes to Weekends in a row')
        confirm.get_by_role('textbox').fill('Agreed at the rota meeting')
        with page.expect_request(lambda r: r.method == 'POST' and r.url.endswith('/api/commands') and r.post_data_json['kind'] == 'rule.propose') as sent:
            confirm.get_by_role('button', name='Propose', exact=True).click()
        payload = sent.value.post_data_json['payload']
        # The same proposal the line editor always sent for these choices.
        assert {k: payload[k] for k in ('catalogue_id', 'catalogue_version', 'expected_policy_id', 'expected_revision', 'on', 'settings', 'reason')} == {
            'catalogue_id': 'weekends_in_a_row', 'catalogue_version': 2, 'expected_policy_id': None, 'expected_revision': None, 'on': True, 'settings': {},
            'reason': 'Agreed at the rota meeting'}
        assert [row['numbers'] for row in payload['lines']] == [{'max': {'value': 2, 'level': 'mandatory'}}]
        expect(page.locator('.rc-waiting')).to_contain_text('Everyone: at most 2 weekends in a row')
        # The change is on this page: no second link to it, and nothing more to propose (issue 1398).
        expect(page.locator('.topbar').get_by_role('button', name=re.compile('^Propose'))).to_have_count(0)
        expect(page.get_by_role('button', name='Open it', exact=True)).to_have_count(0)
    finally:
        context.close()


def test_an_exception_is_added_and_the_approver_decides_on_a_before_and_after(browser, live_server, h):
    ids = department(h)
    other = named(h, 'people', h.seed['people'][1])
    context, page = in_words(browser, live_server)
    try:
        navigate(page, 'rules/workload_limit')
        words = page.locator('.rp-words')
        words.locator(f'li[data-line="{ids[0]}"] .rt-ln-text').click()
        panel = page.locator('.rc-line-panel')
        panel.get_by_role('spinbutton', name='Maximum').fill('6')
        panel.get_by_role('button', name='Keep change', exact=True).click()
        expect(words.locator(f'li[data-line="{ids[0]}"]')).to_contain_text('at most 6 duties per calendar week')
        expect(words.locator(f'li[data-line="{ids[0]}"]')).to_contain_text('Changed')
        page.get_by_role('button', name='New line: a person, rank, clinic or #tag', exact=True).click()
        page.get_by_role('combobox', name=re.compile('New line')).fill(other)
        page.get_by_role('option', name=re.compile(re.escape(other))).first.click()
        expect(panel.locator('.rc-says-text')).to_contain_text(f'{other}: ')
        panel.get_by_role('spinbutton', name='Maximum').fill('3')
        panel.get_by_role('button', name='Propose…', exact=True).click()
        confirm = page.get_by_role('dialog', name='Propose 2 changes to Workload limit')
        confirm.get_by_role('textbox').fill('Winter plan')
        confirm.get_by_role('button', name='Propose', exact=True).click()
        expect(page.locator('.rc-waiting')).to_be_visible()
    finally:
        context.close()
    context, page = in_words(browser, live_server, 'approver')
    try:
        navigate(page, 'rules')
        # The decision is a mark on its rule's row, and a tab with its count.
        expect(page.get_by_role('button', name=re.compile(r'^Waiting for approval 1$'))).to_be_visible()
        item(page, 'workload_limit').get_by_role('button', name='Workload limit: Waiting for approval: review the change').click()
        panel = page.locator('.rc-line-panel')
        changed = panel.locator('.rs-change[data-change=changed]')
        expect(changed.locator('.rs-side').nth(0)).to_have_text(re.compile(r'^Now\s*Everyone: at most 5 duties per calendar week \(mandatory\)\.$'))
        expect(changed.locator('.rs-side').nth(1)).to_have_text(re.compile(r'^Proposed\s*Everyone: at most 6 duties per calendar week \(mandatory\)\.$'))
        expect(panel.locator('.rs-change[data-change=added]')).to_contain_text(f'{other}: at most 3 duties per calendar week')
        expect(panel).to_contain_text('Winter plan')
        assert panel.locator('footer .button.primary').all_inner_texts() == ['Approve and activate']
        panel.get_by_role('button', name='Approve and activate', exact=True).click()
        expect(page.locator('.toast')).to_contain_text('Workload limit: the change is active.')
        expect(item(page, 'workload_limit').locator('.rg-step').filter(has_text='everyone')).to_have_text(re.compile(r'^≤ 6\s*everyone$'))
    finally:
        context.close()


def test_opening_and_keeping_a_complex_rule_changes_nothing(browser, live_server, h):
    """Nested filters, Each, own settings, hours, dates, a note and a mixed strength survive opening, keeping and leaving."""
    flag(h, legacy=False)
    nested = {'match': 'all', 'conditions': [{'match': 'any', 'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [h.seed['category']]},
                                                                            {'field': 'person_ids', 'op': 'any', 'values': h.seed['people'][:1]}]},
                                             {'field': 'person_ids', 'op': 'none', 'values': h.seed['people'][1:2]}]}
    where = {'match': 'all', 'count': 'each', 'conditions': [{'field': 'service_ids', 'op': 'any', 'values': h.seed['services'][:2]}]}
    v2_rule(h, 'workload_limit', [line({'max': {'value': 5, 'level': 'mandatory'}}, **WEEK),
                                  line({'min': {'value': 2, 'level': 'low'}, 'max': {'value': 6, 'level': 'high'}, 'target': {'value': 4, 'level': 'medium'}},
                                       who=nested, where=where, measure='duties', period={'kind': 'calendar_month'}, weekdays=[0, 2, 4], start_time='08:00',
                                       end_time='18:00', starts_on='2027-01-01', ends_on='2027-07-01', note='Spring cover')],
            settings={'block_quota': {'overtime': 'exclude'}})
    before, _ = stored(h, 'workload_limit')
    lines = before['definition']['rule']['lines']
    context, page = in_words(browser, live_server)
    try:
        sent = []
        page.on('request', lambda r: sent.append(r.post_data_json) if r.method == 'POST' and r.url.endswith('/api/commands') else None)
        navigate(page, 'rules/workload_limit')
        row = page.locator(f'.rp-words li[data-line="{lines[1]["id"]}"]')
        expect(row).to_contain_text('between 2 and 6 duties per calendar month, aiming for 4')
        expect(row).to_contain_text('Mon, Wed, Fri 08:00–18:00')
        expect(row).to_contain_text('Spring cover')
        for text in ('Minimum', 'Advisory · low', 'Maximum', 'Advisory · high', 'Target', 'Advisory · medium'):
            expect(row.locator('.rt-ln-flags')).to_contain_text(text)
        # What the rule sets for every line, and the sentences do not say.
        expect(page.locator('.rt-all-lines')).to_contain_text('Overtime: Not counted')
        for ident in (lines[1]['id'], lines[0]['id']):
            page.locator(f'.rp-words li[data-line="{ident}"] .rt-ln-text').click()
            panel = page.locator('.rc-line-panel')
            expect(panel.locator('.rc-says-text')).not_to_be_empty()
            panel.get_by_role('button', name='Keep change', exact=True).click()
            expect(page.locator('.rp-words li.rc-changed')).to_have_count(0)
        expect(page.locator('.topbar').get_by_role('button', name=re.compile('^Propose')).locator('visible=true')).to_have_count(0)
        page.get_by_role('radio', name='Table', exact=True).click()
        expect(page.locator('[data-table=rule-line-db] tr[data-row]')).to_have_count(2)
        page.get_by_role('radio', name='In words', exact=True).click()
        navigate(page, 'rules')
        assert not [x for x in sent if x['kind'].startswith(('rule.', 'policy.'))]
    finally:
        context.close()
    after, proposed = stored(h, 'workload_limit')
    assert proposed is None and after['revision'] == before['revision']
    assert [{k: row.get(k) for k in SHARED} for row in after['definition']['rule']['lines']] == [{k: row.get(k) for k in SHARED} for row in copy.deepcopy(lines)]


def test_a_safety_rule_offers_nothing_weaker(browser, live_server, h):
    """Invariant 1 in the interface: no off switch, no strength to choose, and the bar's Rule off skips it."""
    department(h)
    context, page = in_words(browser, live_server)
    try:
        # A rule that is not a safety rule keeps its switch.
        navigate(page, 'rules/days_off_together')
        expect(page.get_by_role('switch', name='Days off together on or off')).to_be_visible()
        navigate(page, 'rules/duty_spacing')
        expect(page.get_by_role('img', name=re.compile('^Safety · always mandatory'))).to_be_visible()  # said once, by its badge
        expect(page.locator('.rc-summary')).not_to_contain_text('Always on')
        expect(page.locator('#main input[role=switch]')).to_have_count(0)
        page.locator('.rp-words .rt-ln-text').first.click()
        panel = page.locator('.rc-line-panel')
        expect(panel.locator('.rc-strict')).to_contain_text('always mandatory')
        expect(panel.locator('button.rc-strength')).to_have_count(0)
        navigate(page, 'rules')
        for rule in ('Rest between duties', 'Days off together'):
            page.get_by_role('checkbox', name=f'Select {rule}', exact=True).check()
        bar_action(page, 'Rule off')
        expect(item(page, 'days_off_together').locator('.rt-off')).to_be_visible()
        expect(item(page, 'duty_spacing').locator('.rt-off')).to_have_count(0)
        expect(page.locator('.toast')).to_contain_text('is a safety rule: it stays on')
        expect(selection(page)).to_have_count(1)
    finally:
        context.close()


def test_which_rule_applies_is_one_press_away_and_readers_only_read(browser, live_server, h):
    department(h)
    person = named(h, 'people', h.seed['people'][0])
    context, page = in_words(browser, live_server)
    try:
        navigate(page, 'rules')
        page.locator('.topbar').get_by_role('button', name='Which rule applies?', exact=True).click()
        dialog = page.get_by_role('dialog', name='Which rule applies?')
        expect(dialog).to_contain_text('what must hold for them')
        dialog.get_by_label('Person', exact=True).select_option(label=person, force=True)
        expect(dialog.locator('.which-rule-rows')).to_contain_text('Workload limit')
        # The line's own sentence, with the number that holds for this person: not the broader lines it replaces.
        expect(dialog.locator('.which-rule-rows')).to_contain_text(f'{person}: at most 2 duties per calendar week')
        expect(dialog.locator('.which-rule-rows')).not_to_contain_text('at most 5')
    finally:
        context.close()
    context, page = in_words(browser, live_server, 'auditor')
    try:
        navigate(page, 'rules')
        expect(item(page, 'duty_spacing').locator('.rg-step').filter(has_text='everyone')).to_have_text(re.compile(r'^≥ 11\s*h'))
        expect(page.locator('#main input[type=checkbox]')).to_have_count(0)
        for name in ('Add rule', 'Propose'):
            expect(page.locator('.topbar').get_by_role('button', name=name, exact=True)).to_have_count(0)
        navigate(page, 'rules/workload_limit')
        page.locator('.rp-words .rt-ln-text').first.click()
        panel = page.locator('.rc-line-panel')
        expect(panel.locator('.rc-says-text')).to_contain_text('at most 5 duties per calendar week')
        expect(panel.get_by_role('button', name=re.compile('Keep change|Propose'))).to_have_count(0)
    finally:
        context.close()


def test_every_older_address_still_opens_its_rule(browser, live_server, h):
    ids = department(h)
    policy = stored(h, 'workload_limit')[0]['id']
    context, page = in_words(browser, live_server)
    try:
        for route, heading in ((f'rules/workload_limit/{ids[2]}', 'Workload limit'), ('rules/duties_per_week', 'Workload limit'),
                               (f'rules?source={policy}', 'Workload limit'), (f'rules?source={policy}&line_id={ids[1]}', 'Workload limit')):
            page.evaluate("route => { location.hash = '#' + route; }", route)  # an old id becomes the rule's own address
            expect(page.locator('#main .rc-crumb h2')).to_have_text(heading)
            expect(page).to_have_url(re.compile('#rules/workload_limit'))
            expect(page.locator('.rp-words .rt-ln')).to_have_count(3)
        expect(page.locator('.rc-line-panel .rc-says-text')).to_contain_text('at most 4 duties per calendar week')
        page.locator('.rc-line-panel').get_by_role('button', name='Close panel', exact=True).click()
        navigate(page, 'rules?status=waiting')
        expect(page.get_by_role('button', name=re.compile(r'^Waiting for approval \d+$'))).to_have_attribute('aria-pressed', 'true')
        navigate(page, 'rules?exceptions=1')
        expect(page.get_by_role('region', name=re.compile('^Exceptions'))).to_be_visible()
        # A line that is gone says so; it is never swapped for another.
        navigate(page, 'rules/workload_limit/00000000-0000-4000-8000-000000000000')
        expect(page.locator('#main')).to_contain_text('This line is not available in the current rule.')
    finally:
        context.close()


def test_a_department_with_no_rules_starts_from_the_common_ones(browser, live_server, h):
    flag(h, legacy=False)
    fair, _ = stored(h, 'fair_share')
    if fair:
        h.command('approver', 'policy.retire', {'reason': 'An empty department'}, fair['id'], fair['revision'])
    context, page = in_words(browser, live_server)
    try:
        navigate(page, 'rules')
        first = page.locator('.rs-first')
        expect(first).to_contain_text('Everyone: at least 11 hours’ rest between duties')
        first.get_by_role('button', name=re.compile('^Rest between duties')).click()
        expect(page.locator('.rc-line-panel .rc-says-text')).to_have_text('Everyone: at least 11 hours’ rest between duties (mandatory).')
    finally:
        context.close()


def new_line(page, rule):
    navigate(page, f'rules/{rule}')
    page.get_by_role('button', name=re.compile('^New line: ')).click()
    page.get_by_role('option', name=re.compile('^Everyone')).first.click()
    return page.locator('.rc-line-panel')


def test_a_new_line_shows_what_it_still_needs_and_starts_applied_where_there_is_no_number(browser, live_server, h):
    """The second walk through the app: "Line 1: Field required" with the field behind Edit…, and "Give the line a number"
    where the only thing to give was a tick."""
    department(h)
    context, page = in_words(browser, live_server)
    try:
        panel = new_line(page, 'consecutive_duty_days')
        needs = panel.locator('.rc-lp-needs')
        expect(needs).to_contain_text('Duty types')
        expect(needs.get_by_role('button', name='Choose…', exact=True)).to_be_visible()
        panel.get_by_label('Maximum', exact=True).fill('1')
        expect(panel).to_contain_text('at most 1 day in a row on duty types not chosen yet')
        expect(panel).to_contain_text('choose duty types')
        expect(panel).not_to_contain_text('Field required')
        needs.get_by_role('button', name='Choose…', exact=True).click()
        expect(page.locator('.rc-settings')).to_contain_text('Duty types')
        page.keyboard.press('Escape')
        # The line is not kept yet: going to another rule asks first, and it never comes along.
        page.evaluate("location.hash='rules/weekend_shape'")
        ask = page.get_by_role('alert').filter(has_text='Not saved.')
        expect(ask).to_be_visible()
        expect(page.locator('#main')).to_have_attribute('data-loaded-tab', 'consecutive_duty_days')
        expect(needs).to_contain_text('Duty types')
        ask.get_by_role('button', name='Discard changes', exact=True).click()
        expect_loaded(page, 'rules/weekend_shape')
        expect(page.locator('.rc-line-panel')).to_have_count(0)
        panel = new_line(page, 'weekend_shape')
        expect(panel.get_by_label('Applies', exact=True)).to_be_checked()
        expect(panel.get_by_role('button', name='Keep change', exact=True)).to_have_attribute('aria-disabled', 'false')
        expect(panel).not_to_contain_text('Give the line a number')
        expect(panel.locator('.rc-lp-needs')).to_be_hidden()
    finally:
        context.close()
