"""What the page says about a rule that replaces a limit (replacing_rule.ts, #4930), from the real compiled client in Node."""
import json
import subprocess

CLINIC = {'conditions': {'match': 'all', 'conditions': [{'field': 'service_ids', 'op': 'any', 'values': ['clinic']}]}}
RANK = {'conditions': {'match': 'all', 'conditions': [{'field': 'category_ids', 'op': 'any', 'values': ['rank']}]}}
WEEK, DAYS = {'kind': 'max_hours', 'window': 'week'}, {'kind': 'max_consecutive_days'}
MONTH = {'kind': 'block_quota', 'comparison': 'maximum', 'window_alignment': 'calendar_month'}


def said(client_modules, name, *calls):
    script = (f"const m=await import({json.dumps((client_modules / 'replacing_rule.js').as_uri())});"
              f"console.log(JSON.stringify(JSON.parse(process.argv[1]).map(a=>m[{json.dumps(name)}](...a))));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(calls)], capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


def limit(name, rule, sentence):
    return {'name': name, 'definition': {'scope': {}, 'rule': rule}, 'sentence': sentence}


FORTY, FIVE = limit('Hours', {**WEEK, 'hours': 40}, 'At most 40 hours per week.'), limit('Days', {**DAYS, 'maximum': 5}, 'At most 5 days in a row.')


def test_a_rule_for_a_clinic_says_what_holds_there_and_what_in_all(client_modules):
    def hours(number, scope=CLINIC, where='Clinic A', limits=(FORTY,), **more):
        return [where, {'scope': scope, 'rule': {**WEEK, 'hours': number, **more}}, f'At most {number} hours per week.', list(limits)]
    stricter, same, looser, nights, days, month, until = said(
        client_modules, 'replacesWords', hours(12), hours(40), hours(48), hours(48, {'assignment_type_ids': ['night']}, 'Night'),
        ['Clinic A', {'scope': CLINIC, 'rule': {**DAYS, 'maximum': 7}}, 'At most 7 days in a row.', [FIVE]],
        ['Clinic A', {'scope': CLINIC, 'rule': {**MONTH, 'amount': 160}}, 'At most 160 planned hours each month.', [FORTY]], [*hours(12), '2027-07-01'])
    assert stricter == 'Clinic A: at most 12 hours per week there. At most 40 hours per week in all.'
    assert same == 'Clinic A: at most 40 hours per week there. At most 40 hours per week in all.'
    assert looser == 'Clinic A: at most 48 hours per week with work only there. Otherwise at most 40 hours per week in all.'
    assert nights == 'Night: at most 48 hours per week with only this work. Otherwise at most 40 hours per week in all.'
    assert days == 'Clinic A: at most 7 days in a row when the last of them has work there. Otherwise at most 5 days in a row in all.'
    assert month == ('Clinic A: at most 160 planned hours each month there. At most 40 hours per week in all. '
                     'This rule can’t loosen Hours: the two count differently.')
    assert until == 'Clinic A: at most 12 hours per week there, on its dates. At most 40 hours per week in all.'


def test_a_number_for_each_clinic_never_loosens_the_limit_for_all_of_them(client_modules):
    line = CLINIC['conditions']['conditions'][0]
    each = {'conditions': {'match': 'all', 'conditions': [{**line, 'values': ['clinic', 'other'], 'count': 'each'}]}}
    own, = said(client_modules, 'replacesWords', ['Each of Clinic A, Clinic B', {'scope': each, 'rule': {**WEEK, 'hours': 48}}, 'At most 48 hours per week.', [FORTY]])
    assert own == ('Each of Clinic A, Clinic B: at most 48 hours per week there. At most 40 hours per week in all. '
                   'This rule can’t loosen Hours: the two count differently.')
    beside, = said(client_modules, 'replacedWords', [FORTY['definition'], [{'name': 'Each clinic', 'definition': {'scope': each, 'rule': {**WEEK, 'hours': 48}}}]])
    assert beside == 'It also holds in all beside Each clinic.'


def test_a_rule_for_people_says_who_keeps_the_rule_it_replaces(client_modules):
    people, two, advice = said(
        client_modules, 'replacesWords', ['', {'scope': RANK, 'rule': {**WEEK, 'hours': 48}}, '', [FORTY]],
        ['', {'scope': RANK, 'rule': {**WEEK, 'hours': 48}}, '', [FORTY, {**FORTY, 'name': 'More hours'}], '2027-07-01'],
        ['Clinic A', {'scope': CLINIC, 'rule': {'kind': 'preference'}}, '', [limit('Wish', {'kind': 'preference'}, '')]])
    assert people == 'Replaces only Hours for the people this rule matches; everyone else keeps that rule.'
    assert two == 'Replaces only Hours, More hours for the people this rule matches, on its dates; everyone else keeps those rules.'
    assert advice == 'Replaces only Wish for the work this rule names; everyone else, and all other work, keeps that rule.'


def test_a_replaced_limit_says_what_stands_beside_it(client_modules):
    def by(name, number, scope=CLINIC):
        return {'name': name, 'definition': {'scope': scope, 'rule': {**WEEK, 'hours': number}}}
    beside, both, rank = said(client_modules, 'replacedWords', [FORTY['definition'], [by('Clinic A', 12)]],
                              [FORTY['definition'], [by('Clinic A', 12), by('Clinic B', 48)]], [FORTY['definition'], [by('Rank', 12, RANK)]])
    assert beside == 'It also holds in all beside Clinic A.'
    assert both == 'For some people or some of their work this rule is replaced by Clinic B. It also holds in all beside Clinic A.'
    assert rank == 'For some people this rule is replaced by Rank.'


def test_a_new_number_says_which_work_it_holds_for(client_modules):
    hours, days = {**WEEK, 'hours': 40}, {**DAYS, 'maximum': 5}
    person, lower, higher, run, kind = said(client_modules, 'ownNumberWords', ['Hours', hours, 'person', 12], ['Hours', hours, 'service', 12],
                                            ['Hours', hours, 'service', 48], ['Days', days, 'location', 7], ['Hours', {**MONTH, 'amount': 100}, 'type', 120])
    assert person == ('On these dates, this number holds for all of this person’s work, instead of “Hours”. '
                      'It counts the whole week, not only these dates.')
    assert lower == 'On these dates, this number holds for work at this clinic. “Hours” still holds for all work together.'
    assert higher == 'On these dates, this number holds for a week with work only at this clinic. Otherwise “Hours” holds for all work together.'
    assert run == 'On these dates, this number holds when the last of them has work at this place. Otherwise “Days” holds.'
    assert kind == 'On these dates, this number holds for a month with work only of this duty type. Otherwise “Hours” holds for all work together.'


def test_a_new_number_for_a_person_says_what_it_counts_all_of(client_modules):
    block = {'kind': 'block_quota', 'comparison': 'maximum', 'starts_on': '2027-06-14', 'ends_on': '2027-06-28'}
    rules = [block, MONTH, {**block, 'window_alignment': 'fixed', 'window_days': 14}, {**WEEK, 'window': 'rolling', 'window_days': 7},
             {**WEEK, 'window': 'day'}, DAYS, {**block, 'comparison': 'minimum'}]
    said_of = [words.partition(' It counts ')[2] for words in said(client_modules, 'ownNumberWords', *[['Limit', rule, 'person', 2] for rule in rules])]
    assert said_of == [f'the whole {period}, not only these dates.' for period in ('block', 'month', '14-day block', '7 days')] + [''] * 3


def test_whole_days_and_every_weekday_name_no_part_of_the_work(client_modules):
    whole = {'weekdays': [0, 1, 2, 3, 4, 5, 6], 'start_time': '00:00', 'end_time': '24:00'}
    assert said(client_modules, 'namesWork', [None], [{}], [whole], [RANK], [{**whole, 'end_time': '12:00'}], [CLINIC]) == [False] * 4 + [True] * 2
