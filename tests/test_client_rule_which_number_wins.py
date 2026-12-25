"""Which of two lines that both apply may take the other's people (wb_rules_lines.ts): only one that says everything the
other says, at least as strongly. A must never gives way to a wish, a number never to "no number"."""
import json
import subprocess

import pytest

from .test_client_rules_checkbox_reason import PREAMBLE

MUST, WISH = 'mandatory', 'high'
CLINIC = {'match': 'all', 'conditions': [{'field': 'service_ids', 'op': 'any', 'values': ['clinic-1']}]}
DUTY = {'match': 'all', 'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': ['duty-1']}]}


def number(value, level=MUST):
    return {'value': value, 'level': level}


CASES = [  # winner's numbers, loser's numbers, may win, a must would be lost
    ('the same strength', {'max': number(5)}, {'max': number(4)}, True, False),
    ('a must over a wish', {'max': number(5)}, {'max': number(4, WISH)}, True, False),
    ('a wish over a must', {'max': number(5, WISH)}, {'max': number(4)}, False, True),
    ('a weaker wish over a stronger one', {'max': number(5, 'low')}, {'max': number(4, WISH)}, False, False),
    ('a stronger wish over a weaker one', {'max': number(5, 'critical')}, {'max': number(4, 'medium')}, True, False),
    ('no strength said is a must', {'max': {'value': 5}}, {'max': number(4)}, True, False),
    ('a wish over a number with no strength said', {'max': number(5, WISH)}, {'max': {'value': 4}}, False, True),
    ('a strength left to a broader line over a must', {'max': number(5, None)}, {'max': number(4)}, False, True),
    ('a must over a strength left to a broader line', {'max': number(5)}, {'max': number(4, None)}, True, False),
    ('a wish over a strength left to a broader line', {'max': number(5, WISH)}, {'max': number(4, None)}, False, True),
    ('off over a must', {'max': number(5, 'off')}, {'max': number(4)}, False, True),
    ('off over a wish', {'max': number(5, 'off')}, {'max': number(4, 'low')}, False, False),
    ('a wish over off, which counts for nobody', {'max': number(5, 'low')}, {'max': number(4, 'off')}, True, False),
    ('off over off', {'max': number(5, 'off')}, {'max': number(4, 'off')}, True, False),
    ('an unknown word over a must', {'max': number(5, 'urgent')}, {'max': number(4)}, False, True),
    ('an unknown word over the weakest wish', {'max': number(5, 'urgent')}, {'max': number(4, 'low')}, False, False),
    ('an unknown word over the same word', {'max': number(5, 'urgent')}, {'max': number(4, 'urgent')}, False, True),
    ('a wish over an unknown word', {'max': number(5, 'critical')}, {'max': number(4, 'urgent')}, False, True),
    ('a must over an unknown word', {'max': number(5)}, {'max': number(4, 'urgent')}, True, False),
    ('no minimum over a minimum', {'max': number(5), 'min': number(None)}, {'max': number(4), 'min': number(2)}, False, True),
    ('no minimum over a wished minimum', {'max': number(5), 'min': number(None)}, {'max': number(4), 'min': number(2, WISH)}, False, False),
    ('a minimum over no minimum', {'max': number(5), 'min': number(2)}, {'max': number(4), 'min': number(None)}, True, False),
    ('a must maximum, but the other also has a must minimum', {'max': number(5)}, {'max': number(4), 'min': number(2)}, False, True),
    ('one number as strong, the other weaker', {'max': number(5), 'target': number(3, 'low')}, {'max': number(4), 'target': number(2, WISH)}, False, False),
    ('no duties as a wish over no duties as a must', {'apply': number(None, WISH)}, {'apply': number(None)}, False, True),
    ('no duties as a must over no duties as a wish', {'apply': number(None)}, {'apply': number(None, WISH)}, True, False),
]


def answers(client_modules, pairs):
    script = (PREAMBLE + f"const l = await import({json.dumps((client_modules / 'wb_rules_lines.js').as_uri())});\n"
              + f"const pairs = {json.dumps(pairs)}, before = JSON.stringify(pairs);\n"
              + 'const got = pairs.map(([w, o]) => [l.saysAll(w, o), l.losesAMust(w, o)]);\n'
              + "if (JSON.stringify(pairs) !== before) throw new Error('a line was changed');\n"
              + 'console.log(JSON.stringify(got));process.exit(0);\n')
    proc = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_a_number_wins_only_over_one_it_can_stand_in_for(client_modules):
    pairs = [({'id': 'w', 'numbers': w}, {'id': 'o', 'numbers': o}) for _, w, o, _, _ in CASES]
    got = {case[0]: answer for case, answer in zip(CASES, answers(client_modules, pairs))}
    assert got == {name: [wins, lost] for name, _, _, wins, lost in CASES}


@pytest.mark.parametrize('winner,loser,wins', [
    ({}, {}, True),
    ({'weekdays': [0, 1]}, {}, False),
    ({}, {'weekdays': [0, 1]}, True),
    ({'start_time': '08:00', 'end_time': '16:00'}, {}, False),
    ({'starts_on': '2026-10-01'}, {}, False),
    ({'ends_on': '2026-12-01'}, {}, False),
    ({'starts_on': '2026-10-01'}, {'starts_on': '2026-11-01'}, True),
    ({'settings': {'max_duties': {'include_overtime': False}}}, {}, False),
    ({'calendar_entry_id': 'entry-1'}, {}, False),
    ({'where': CLINIC}, {'where': CLINIC}, True),
    ({'where': CLINIC}, {}, False),  # the winner at one clinic, the other line at all
    ({}, {'where': CLINIC}, False),
    ({'where': DUTY}, {'where': CLINIC}, False),
    ({'where': DUTY}, {}, False),  # one duty type against all
    ({'measure': 'duties'}, {'measure': 'scheduled_hours'}, False),
    ({'apply_max_deficit': 2}, {}, False),
    ({}, {'apply_max_deficit': 0}, False),
    ({'source_bindings': {'max': {'primitive_kind': 'max_duties'}}}, {}, False),
    ({'period': {'kind': 'calendar_month'}}, {'period': {'kind': 'calendar_week'}}, False),
])
def test_it_also_holds_at_the_same_places_for_all_the_days_and_counts_the_same_way(client_modules, winner, loser, wins):
    pair = tuple({'id': i, 'numbers': {'max': number(n)}, **more} for i, n, more in (('w', 5, winner), ('o', 4, loser)))
    assert answers(client_modules, [pair]) == [[wins, False]]


def named(field, *values, op='any'):
    return {'field': field, 'op': op, 'values': list(values)}


WINNERS = {'a rank': named('category_ids', 'rank-1'), 'a tag': named('tags', 'tag-1'), 'a person': named('person_ids', 'ana')}
LOSERS = {  # who the losing line names, and whether people can be left out of it
    'everyone': (None, False),
    'everyone, written as an empty list': ({'match': 'all', 'conditions': []}, False),
    'a rank': ({'match': 'all', 'conditions': [named('category_ids', 'rank-2')]}, True),
    'a tag': ({'match': 'all', 'conditions': [named('tags', 'tag-2')]}, True),
    'people': ({'match': 'all', 'conditions': [named('person_ids', 'ana', 'ben')]}, True),
    'people of a rank': ({'match': 'all', 'conditions': [named('person_ids', 'ana', 'ben'), named('category_ids', 'rank-2')]}, True),
    'one group under "any of"': ({'match': 'any', 'conditions': [named('person_ids', 'ana', 'ben')]}, True),
    'two groups under "any of"': ({'match': 'any', 'conditions': [named('category_ids', 'rank-2'), named('tags', 'tag-2')]}, False),
    'everyone but a tag': ({'match': 'all', 'conditions': [named('tags', 'tag-2', op='none')]}, True),
}


def test_leaving_people_out_never_changes_how_specific_a_line_is(client_modules):
    """As the server rates it (rule_lines.tier): a line for everyone that leaves people out is a line for a group, and takes
    the number of every other line for everyone."""
    from packages.domain.rule_lines import tier
    pairs = [(who, {'match': 'all', 'conditions': [out]}) for who, _ in LOSERS.values() for out in WINNERS.values()]
    script = (PREAMBLE + f"const l = await import({json.dumps((client_modules / 'wb_rules_lines.js').as_uri())});\n"
              + f"console.log(JSON.stringify({json.dumps(pairs)}.map(([who, out]) => [l.keepsGroup({{who}}), l.without(who, out)])));process.exit(0);\n")
    proc = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-4000:]
    got = json.loads(proc.stdout.strip().splitlines()[-1])
    allowed = [keeps for _, keeps in LOSERS.values() for _ in WINNERS]
    assert [keeps for keeps, _ in got] == allowed
    assert all(tier({'who': before}) == tier({'who': after}) for (before, _), (keeps, after) in zip(pairs, got) if keeps)
    assert [tier({'who': after}) for _, after in got[:len(WINNERS)]] == [2] * len(WINNERS) and tier({'who': None}) == 1
