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


def test_a_rule_says_what_keeps_the_rule_it_replaces(client_modules):
    people, week, days, month, advice, until = said(
        client_modules, 'replacesWords', ['Hours', 1, {'scope': RANK, 'rule': WEEK}], ['Hours', 1, {'scope': CLINIC, 'rule': WEEK}],
        ['Days', 1, {'scope': {'weekdays': [5, 6]}, 'rule': DAYS}], ['A, B', 2, {'scope': {'service_id': 'clinic'}, 'rule': MONTH}],
        ['Wish', 1, {'scope': CLINIC, 'rule': {'kind': 'preference'}}], ['Hours', 1, {'scope': RANK, 'rule': WEEK}, '2027-07-01'])
    assert people == 'Replaces only Hours for the people this rule matches; everyone else keeps that rule.'
    assert until == 'Replaces only Hours for the people this rule matches, on its dates; everyone else keeps that rule.'
    other = 'for the work this rule names; everyone else, and all other work, keeps'
    assert week == f'Replaces only Hours {other} that rule. With both in one week, all of it counts and the lower number holds.'
    assert days == f'Replaces only Days {other} that rule. Days of other work still count.'
    assert month == f'Replaces only A, B {other} those rules. With both in one month, all of it counts and the lower number holds.'
    assert advice == f'Replaces only Wish {other} that rule.'


def test_a_new_number_says_which_work_it_holds_for(client_modules):
    person, clinic, days, kind = said(client_modules, 'ownNumberWords', ['Hours', WEEK, 'person'], ['Hours', WEEK, 'service'],
                                      ['Days', DAYS, 'location'], ['Hours', MONTH, 'type'])
    assert person == 'On these dates, this number holds for all of this person’s work, instead of “Hours”.'
    assert clinic == ('On these dates, this number holds for a week with work only at this clinic. With work elsewhere in the same week, '
                      'all of it counts and the lower number holds.')
    assert days == 'On these dates, this number holds for work at this place. Days with work elsewhere still count.'
    assert kind.startswith('On these dates, this number holds for a month with work only of this duty type. With work of other types')


def test_whole_days_and_every_weekday_name_no_part_of_the_work(client_modules):
    whole = {'weekdays': [0, 1, 2, 3, 4, 5, 6], 'start_time': '00:00', 'end_time': '24:00'}
    assert said(client_modules, 'namesWork', [None], [{}], [whole], [RANK], [{**whole, 'end_time': '12:00'}], [CLINIC]) == [False] * 4 + [True] * 2
