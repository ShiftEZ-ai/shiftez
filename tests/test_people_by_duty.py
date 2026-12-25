"""One line's people on many duties at once are exactly the people `scope_applies` finds one duty at a time."""
from datetime import date, timedelta
import json
import random

import pytest

from packages.domain import conditions
from packages.domain.conditions import people_by_duty, scope_applies
from packages.domain.time import local_midnight
from packages.domain.validation import index_person_rows

ZONE = 'Europe/London'
FIRST, LAST = date(2027, 3, 1), date(2027, 3, 15)
A, B = local_midnight(FIRST, ZONE), local_midnight(LAST, ZONE)
WHOLE = {'starts_on': '2027-01-01', 'ends_on': None, 'active': True}


def named(*ids, **more):
    return {i: {'id': i, 'name': i, 'department_id': 'dep', **WHOLE, **more} for i in ids}


def snapshot(sessions=24):
    """Ranks change inside the window, one skill holds at one clinic only, and one place lies inside another."""
    people = {f'p{n}': {'id': f'p{n}', 'active': True, 'tags': ['Night'] if n % 3 == 0 else []} for n in range(6)}

    def rows(key, choose, **more):
        return [{'id': f'{key}-{p}-{n}', 'person_id': p, 'department_id': 'dep', **WHOLE, **more, **row}
                for p in people for n, row in enumerate(choose(int(p[1:])))]
    shifts = []
    for n in range(sessions):
        start = A + timedelta(days=n % 13, hours=8 + 11 * (n % 2))
        shifts.append({'id': f's{n}', 'start': start.isoformat(), 'end': (start + timedelta(hours=6)).isoformat(),
                       'service_ids': [['c0'], ['c1'], ['c0', 'c1']][n % 3], 'location_id': ['site', 'ward', None][n % 4 % 3],
                       'assignment_type_id': f't{n % 5 % 2}', 'participants': [],
                       'series_snapshot': {'definition': {'default_person_ids': [f'p{n % 4}']}} if n % 5 == 0 else None})
    data = {
        'organisation': {'timezone': ZONE, 'week_start': 0}, 'people': people, 'shifts': shifts, 'policies': [],
        'categories': named('r0', 'r1'), 'capabilities': named('k0', 'k1'), 'programmes': named('g0'),
        'cohorts': named('h0', programme_id='g0'), 'rotation_types': named('x0', 'x1'), 'services': named('c0', 'c1'),
        'types': named('t0', 't1'), 'locations': {**named('site'), **named('ward', parent_id='site')},
        'date_sets': {'break': {'id': 'break', 'name': 'Break', 'active': True, 'entries': [
            {'id': 'week', 'name': 'Week', 'repeat': 'once', 'first_day': '2027-03-04', 'last_day': '2027-03-07'}]}},
        'availability': [], 'tags': {},
        'memberships': rows('member', lambda n: [{'category_id': 'r0', 'ends_on': '2027-03-06'},
                                                 {'category_id': 'r1', 'starts_on': '2027-03-06'}] if n % 2 else
                            [{'category_id': f'r{n // 2 % 2}'}]),
        'grants': rows('grant', lambda n: [{'capability_id': 'k0', 'service_id': ['c0', None, 'c1'][n % 3]},
                                           *([{'capability_id': 'k1', 'service_id': None}] if n > 3 else [])], revoked=False),
        'programme_memberships': rows('programme', lambda n: [{'programme_id': 'g0', 'ends_on': '2027-03-09'}] if n % 2 else []),
        'eligibilities': rows('eligible', lambda n: [{'service_id': f'c{n % 2}'}]),
        'rotations': rows('rotation', lambda n: [{'rotation_type_id': f'x{n % 2}', 'cohort_id': 'h0', 'ends_on': '2027-03-11'}] if n < 4 else []),
    }
    return {**data, '_person_rows': index_person_rows(data)}


LINES = [{'field': field, 'op': op, 'values': values} for field, choices in {
    'person_ids': (['p0', 'p1', 'p2'],), 'category_ids': (['r0'], ['r1']), 'capability_ids': (['k0'], ['k0', 'k1']),
    'programme_ids': (['g0'],), 'rotation_type_ids': (['x1'],), 'cohort_ids': (['h0'],), 'tags': (['night'],),
    'eligible_service_ids': (['c0'],), 'service_ids': (['c0'], ['c0', 'c1']), 'location_ids': (['site'], ['ward']),
    'assignment_type_ids': (['t0'],), 'usual_assignee_ids': (['p0', 'p1'],),
}.items() for values in choices for op in ('any', 'all', 'none')] + [
    *({'field': 'date_set_ids', 'op': op, 'values': ['break']} for op in ('any', 'none')),
    {'field': 'date', 'op': 'on_or_after', 'value': '2027-03-05'},
    {'field': 'date', 'op': 'is', 'value': {'kind': 'relative', 'token': 'duty_day'}},
    {'field': 'date', 'op': 'between', 'value': ['2027-03-03', '2027-03-04']},
    # An internal line is asked once for each duty: what it reads stays inside its own value.
    {'field': conditions.COUNT_BUCKET, 'op': 'any', 'values': [json.dumps([{'match': 'all', 'conditions': [
        {'field': 'service_ids', 'op': 'any', 'values': ['c0', 'c1'], 'count': 'each'}]}, [['0:service_ids', 'c1']]])]},
]
FLAT = [{}, {'service_ids': ['c0']}, {'assignment_type_id': 't1'}, {'location_id': 'site'}, {'category_ids': ['r1']},
        {'programme_id': 'g0'}, {'rotation_type_id': 'x0'}, {'person_ids': ['p1', 'p3']}, {'capability_ids': ['k0']},
        {'tags': ['night']}, {'weekdays': [5], 'start_time': '20:00', 'end_time': '23:00'}]


def tree(draw, depth=2):
    return {'match': draw.choice(['all', 'any']), 'conditions': [
        tree(draw, depth - 1) if depth and draw.random() < .4 else draw.choice(LINES) for _ in range(draw.randint(1, 3))]}


def one_by_one(data, scope, shift):
    return {p for p in data['people'] if scope_applies(data, scope, p, shift, A, B)}


@pytest.mark.parametrize('seed', range(4))
def test_people_by_duty_agrees_with_every_person_and_duty_asked_alone(seed):
    draw, data = random.Random(seed), snapshot()
    scopes = [{**draw.choice(FLAT), **draw.choice(FLAT), 'conditions': tree(draw)} for _ in range(60)]
    if seed == 0:
        scopes += FLAT + [{'conditions': {'match': match, 'conditions': [line, {'field': 'person_ids', 'op': 'any', 'values': ['p5']}]}}
                          for line in LINES for match in ('all', 'any')]
    answers = set()
    for scope in scopes:
        read = people_by_duty(data, scope, data['people'], A, B)
        for shift in data['shifts']:
            people = read(shift)
            assert people == one_by_one(data, scope, shift), (scope, shift)
            answers.add(people)
    assert len(answers) > 10  # The scopes tell people and duties apart, so agreement means something.


@pytest.mark.parametrize('scope,asked', [
    ({'service_ids': ['c0'], 'category_ids': ['r1']}, 1),
    ({'conditions': {'match': 'all', 'conditions': [LINES[0], {'field': 'usual_assignee_ids', 'op': 'any', 'values': ['p0']}]}}, 1),
    ({'conditions': {'match': 'any', 'conditions': [LINES[0], {'field': 'usual_assignee_ids', 'op': 'none', 'values': ['p0']}]}}, 5),
    ({'capability_ids': ['k0']}, 18),  # A skill may hold at one clinic only: once for each clinic, place and type.
])
def test_people_are_asked_once_for_the_duty_facts_a_scope_reads(monkeypatch, scope, asked):
    data, calls = snapshot(sessions=240), []
    monkeypatch.setattr(conditions, 'scope_applies', lambda *args: calls.append(args[2]) or scope_applies(*args))
    read = people_by_duty(data, scope, data['people'], A, B)
    assert any([read(shift) for shift in data['shifts']])
    assert 0 < len(calls) <= asked * len(data['people'])
