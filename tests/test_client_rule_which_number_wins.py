"""Which of two lines that both apply may take the other's people (wb_rules_lines.ts): only one that says everything the
other says, at least as strongly. A must never gives way to a wish, a number never to "no number"."""
import json
import subprocess

import pytest
from pydantic import ValidationError

from packages.contracts.schemas import Conditions
from packages.domain.conditions import scope_matches_throughout, tagged_rule_inputs
from packages.domain.rule_lines import scope_of, tier
from packages.domain.time import aware

from .rota_strategies import DEPARTMENT, RANK, snapshot, uid
from .test_client_rules_checkbox_reason import PREAMBLE

MUST, WISH = 'mandatory', 'high'
CLINIC = {'match': 'all', 'conditions': [{'field': 'service_ids', 'op': 'any', 'values': ['clinic-1']}]}
DUTY = {'match': 'all', 'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': ['duty-1']}]}


def number(value, level=MUST):
    return {'value': value, 'level': level}


CASES = [  # winner's numbers, loser's numbers, may win, what is a must for certain would be lost
    ('the same strength', {'max': number(5)}, {'max': number(4)}, True, False),
    ('a must over a wish', {'max': number(5)}, {'max': number(4, WISH)}, True, False),
    ('a wish over a must', {'max': number(5, WISH)}, {'max': number(4)}, False, True),
    ('a weaker wish over a stronger one', {'max': number(5, 'low')}, {'max': number(4, WISH)}, False, False),
    ('a stronger wish over a weaker one', {'max': number(5, 'critical')}, {'max': number(4, 'medium')}, True, False),
    ('no strength said is a must', {'max': {'value': 5}}, {'max': number(4)}, True, False),
    ('a wish over a number with no strength said', {'max': number(5, WISH)}, {'max': {'value': 4}}, False, False),
    ('a strength left to a broader line over a must', {'max': number(5, None)}, {'max': number(4)}, False, True),
    ('a must over a strength left to a broader line', {'max': number(5)}, {'max': number(4, None)}, True, False),
    ('a wish over a strength left to a broader line', {'max': number(5, WISH)}, {'max': number(4, None)}, False, False),
    ('off over a must', {'max': number(5, 'off')}, {'max': number(4)}, False, True),
    ('off over a wish', {'max': number(5, 'off')}, {'max': number(4, 'low')}, False, False),
    ('a wish over off, which counts for nobody', {'max': number(5, 'low')}, {'max': number(4, 'off')}, True, False),
    ('off over off', {'max': number(5, 'off')}, {'max': number(4, 'off')}, True, False),
    ('an unknown word over a must', {'max': number(5, 'urgent')}, {'max': number(4)}, False, True),
    ('an unknown word over the weakest wish', {'max': number(5, 'urgent')}, {'max': number(4, 'low')}, False, False),
    ('an unknown word over the same word', {'max': number(5, 'urgent')}, {'max': number(4, 'urgent')}, False, False),
    ('a wish over an unknown word', {'max': number(5, 'critical')}, {'max': number(4, 'urgent')}, False, False),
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
    ({'starts_on': '2026-11-01'}, {'starts_on': '2026-10-01'}, False),  # the winner begins a month later
    ({'starts_on': '2026-10-01'}, {'starts_on': '2026-10-01'}, True),
    ({'ends_on': '2026-11-01'}, {'ends_on': '2026-12-01'}, False),  # the winner ends a month before
    ({'ends_on': '2026-12-01'}, {'ends_on': '2026-12-01'}, True),
    ({'ends_on': '2026-12-01'}, {'ends_on': '2026-11-01'}, True),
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


def left_out(client_modules, pairs):
    """Each line's who after leaving out the people the other names, or None where the page must not offer it."""
    script = (PREAMBLE + f"const l = await import({json.dumps((client_modules / 'wb_rules_lines.js').as_uri())});\n"
              + f"const pairs = {json.dumps(pairs)}, before = JSON.stringify(pairs), got = pairs.map(([who, out]) => l.without(who, out));\n"
              + "if (JSON.stringify(pairs) !== before) throw new Error('a line was changed');\n"
              + "process.stdout.write(JSON.stringify(got), () => process.exit(0));\n")  # all of it, before the end
    proc = subprocess.run(['node', '--input-type=module'], input=script, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_leaving_people_out_never_changes_how_specific_a_line_is(client_modules):
    """As the server rates it (rule_lines.tier): a line for everyone that leaves people out is a line for a group, and takes
    the number of every other line for everyone."""
    pairs = [(who, {'match': 'all', 'conditions': [out]}) for who, _ in LOSERS.values() for out in WINNERS.values()]
    got = left_out(client_modules, pairs)
    assert [after is not None for after in got] == [may for _, may in LOSERS.values() for _ in WINNERS]
    assert all(tier({'who': before}) == tier({'who': after}) for (before, _), after in zip(pairs, got) if after)


R1, R2, T1, T2, TP, G1, G2 = RANK, uid('rank-2'), uid('tag-1'), uid('tag-2'), uid('tag-people'), uid('programme-1'), uid('programme-2')
P = [uid(f'p{n}') for n in range(8)]
CHOICES = {'category_ids': [R1, R2], 'tags': [T1, T2], 'programme_ids': [G1, G2], 'person_ids': [P[0], P[3]]}


def department():
    """Eight people in two ranks, tags and programmes that overlap; the last one changes rank between the two duties."""
    data = snapshot({'zone': 'Etc/GMT-2', 'first': '2026-10-12', 'people': 8, 'duties': [[0, 'day'], [2, 'day']], 'rules': [], 'leave': [],
                     'cover': {'day': [0, None]}, 'placed': []})
    since = {'starts_on': '2020-01-01', 'ends_on': None, 'active': True}
    data['categories'][R2] = {**data['categories'][R1], 'id': R2, 'name': 'Second synthetic rank'}
    ranks = [(n, R1, {}) for n in (0, 1, 2, 3)] + [(n, R2, {}) for n in (3, 4, 5, 6)] + [(7, R1, {'ends_on': '2026-10-13'}), (7, R2, {'starts_on': '2026-10-13'})]
    data['memberships'] = [{**data['memberships'][0], 'id': uid(f'm{k}'), 'person_id': P[n], 'category_id': rank, **more} for k, (n, rank, more) in enumerate(ranks)]
    for i, name, members in ((T1, 'evening', (0, 1, 3, 4, 7)), (T2, 'weekend', (1, 2, 4, 5)), (TP, 'a_few', (0, 4))):
        data['tags'][i] = {'id': i, 'name': name, 'members': {'people': [P[n] for n in members]}}
    for i, name, members in ((G1, 'Programme 1', (0, 1, 4)), (G2, 'Programme 2', (1, 3, 6))):
        data['programmes'][i] = {'id': i, 'name': name, 'department_id': DEPARTMENT, **since}
        data['programme_memberships'] += [{'id': uid(f'{name}{n}'), 'person_id': P[n], 'programme_id': i, **since, 'ends_on': '2030-01-01'} for n in members]
    return data


def forms(field, values):
    """Every form the contract allows for a condition on people (schemas.Condition)."""
    yield from (named(field, *values), named(field, values[0]), named(field, *values, op='all'), named(field, values[0], op='none'),
                {**named(field, *values), 'count': 'each'}, {'field': field, 'op': 'empty', 'values': []}, {'field': field, 'op': 'not_empty', 'values': []})
    for op in ('any', 'all', 'none', 'is', 'is_not'):
        for value in (values[:1], values, values[0]):
            for operand in ({'kind': 'absolute', 'value': value}, value):
                yield {'field': field, 'op': op, 'values': [], 'value': operand}


def groups(c):
    """The same condition alone, beside others, and nested."""
    wide = named('tags', T1, T2)
    yield {'match': 'all', 'conditions': [c]}
    yield {'match': 'any', 'conditions': [c]}
    yield {'match': 'all', 'conditions': [wide, c]}
    yield {'match': 'any', 'conditions': [wide, c]}
    yield {'match': 'all', 'conditions': [wide, {'match': 'all', 'conditions': [c]}]}
    yield {'match': 'all', 'conditions': [{'match': 'any', 'conditions': [wide, c]}]}
    yield {'match': 'all', 'conditions': [wide, c, named(c['field'], CHOICES[c['field']][1], op='none')]}
    yield {'match': 'all', 'count': 'each', 'conditions': [wide, c]}


def valid(who):
    try:
        return Conditions.model_validate(who).model_dump(mode='json')
    except ValidationError:
        return None


def test_the_line_then_holds_for_whoever_it_held_for_without_the_others_and_nobody_else(client_modules):
    """By the server's own reading, per person and duty, for every form a condition can be stored in: nothing a line says of
    its people is dropped, whichever way it is written."""
    whos = [who for field, values in CHOICES.items() for form in forms(field, values) for who in map(valid, groups(form)) if who]
    others = [named('category_ids', R1), named('category_ids', R2), named('tags', T2), named('programme_ids', G1),
              named('person_ids', P[0], P[4]), named('person_ids', TP)]
    pairs = [(who, valid({'match': 'all', 'conditions': [other]})) for who in whos for other in others]
    got = left_out(client_modules, pairs)
    data, cache = department(), {}

    def holds(who):
        key = json.dumps(who, sort_keys=True)
        if key not in cache:
            policy = {'id': uid('rule'), 'definition': {'scope': scope_of({'who': who}), 'rule': {'kind': 'max_duties'}}}
            context = tagged_rule_inputs({**data, 'policies': [policy]})
            scope = context['policies'][0]['definition']['scope']
            cache[key] = {(person, shift['id']) for shift in data['shifts'] for person in P
                          if scope_matches_throughout(context, scope, person, shift, aware(shift['start']), aware(shift['end']))}
        return cache[key]

    wrong, met = [], 0
    for (who, other), after in zip(pairs, got):
        if after is None:
            continue
        assert valid(after), f'the server refuses {after}'
        met += bool(holds(who) & holds(other))
        if holds(after) != holds(who) - holds(other) or tier({'who': after}) != tier({'who': who}):
            wrong.append((who, other, after))
    assert not wrong, f'{len(wrong)} of {len(pairs)}, such as {wrong[:3]}'
    assert met > 300, 'too few of these lines share anyone with the other'


def test_no_people_are_left_out_where_the_line_could_not_say_so(client_modules):
    """Joined by "any of", each person counted on their own, a list that is full, or others that are not one plain list."""
    rank, tag, one = named('category_ids', R1), named('tags', T1), {'match': 'all', 'conditions': [named('category_ids', R2)]}
    full = {'match': 'all', 'conditions': [named('tags', uid(f't{n}')) for n in range(20)]}
    many = {'match': 'all', 'conditions': [tag, named('category_ids', *(uid(f'r{n}') for n in range(500)), op='none')]}
    mine = {'match': 'all', 'conditions': [tag]}
    refused = [({'match': 'any', 'conditions': [rank, tag]}, one), ({'match': 'all', 'count': 'each', 'conditions': [tag]}, one), (full, one), (many, one),
               (mine, {'match': 'all', 'conditions': [rank, tag]}), (mine, {'match': 'all', 'count': 'each', 'conditions': [rank]}),
               *((mine, {'match': 'all', 'conditions': [c]}) for c in ({**rank, 'count': 'each'}, {**rank, 'op': 'none'}, {**rank, 'op': 'all'},
                                                                       {'field': 'category_ids', 'op': 'any', 'values': [], 'value': [R1]}))]
    assert left_out(client_modules, refused) == [None] * len(refused)
