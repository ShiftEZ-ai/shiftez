"""An exception that never helps is said on its line, and only where taking the line away changes nothing in the rota check."""
import copy
import random
import uuid
from datetime import datetime, timedelta

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain.rule_no_effect import without_effect
from packages.domain.validation import evaluate

SITE, ROOM, ELSEWHERE = (f'00000000-0000-4000-8000-0000000000{n}' for n in ('a1', 'a2', 'a3'))
PLACES = {SITE: None, ROOM: SITE, ELSEWHERE: None}
WEEK = {'max_duties': {'window': 'week'}}


def one(field, *values):
    return {'match': 'all', 'conditions': [{'field': field, 'op': 'any', 'values': list(values)}]}


def line(key, value, level='mandatory', **more):
    return {'id': str(uuid.uuid4()), 'numbers': {key: {'value': value, 'level': level}}, **more}


def rule(entry, lines, department):
    definition = PolicyDefinition.model_validate({'rule': {'kind': 'catalogue', 'id': entry, 'catalogue_version': 2, 'on': True, 'lines': lines}}).model_dump(mode='json')
    return {'id': '00000000-0000-4000-8000-0000000000f1', 'name': entry, 'kind': 'catalogue', 'status': 'active', 'active': True, 'revision': 1,
            'department_id': department, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': definition}


def reach(policy, people):
    """Every person has the one rank of the demo department, so a line reaches the people it names, or all."""
    return {row['id']: {p for p in people if p in named} if (named := [v for c in (row['who'] or {}).get('conditions', []) if c['field'] == 'person_ids' for v in c['values']]) else set(people)
            for row in policy['definition']['rule']['lines']}


def said(entry, lines, people):
    policy = rule(entry, lines, 'd')
    return {n + 1: {key: [k + 1 for k in ks] for key, ks in first.items()} for n, first in without_effect(policy, reach(policy, people), PLACES).items()}


@pytest.fixture
def rota(h):
    made = h.shift(h.workspace())['workspace']
    data = h.snapshot(made)
    booked = data['locations'][data['shifts'][0]['location_id']]
    data['locations'].update({place: {**copy.deepcopy(booked), 'id': place, 'name': 'Synthetic place', 'parent_id': above, 'capacity': None} for place, above in PLACES.items()})
    data['policies'], data['exceptions'] = [], []
    return data


def with_shifts(data, shifts):
    """`shifts`: (day of October 2026, hour, clinic, place, people)."""
    [first], out = data['shifts'], []
    for n, (day, hour, clinic, place, people) in enumerate(shifts):
        start = datetime.fromisoformat('2026-10-01T00:00:00+02:00') + timedelta(days=day - 1, hours=hour)
        times = {'start': start.isoformat(), 'end': (start + timedelta(hours=4)).isoformat()}
        out.append({**copy.deepcopy(first), **times, 'id': str(uuid.UUID(int=n + 1)), 'service_ids': [clinic], 'location_id': place,
                    'participants': [{**copy.deepcopy(first['participants'][0]), 'person_id': p, 'segments': [], 'id': str(uuid.UUID(int=n * 10 + i + 100)), **times} for i, p in enumerate(people)]})
    return {**data, 'shifts': out, 'focus_ids': [s['id'] for s in out]}


def found(data, entry, lines, errors=False):
    policy = rule(entry, lines, data['department_id'] if 'department_id' in data else data['workspace']['department_id'])
    out = evaluate({**copy.deepcopy(data), 'policies': [policy]})['findings']
    return {(f.get('person_id'), f.get('shift_id') if entry == 'people_per_session' else None) for f in out if f.get('rule_id') == policy['id'] and (not errors or f['severity'] == 'error')}


def test_the_cases_the_audit_found_silent(h):
    a, b, c = people = h.seed['people']
    clinic, other = h.seed['services'][:2]
    everyone = line('max', 2, settings=WEEK)
    looser = lambda **more: said('workload_limit', [everyone, line('max', 4, settings=WEEK, **more)], people)  # noqa: E731
    never = {2: {'max': [1]}}
    assert looser(who=one('person_ids', a), where=one('service_ids', clinic)) == never  # one person at one clinic
    assert looser(who=one('person_ids', a), weekdays=[0, 1, 2, 3, 4]) == never  # one person from Monday to Friday
    assert looser(who=one('person_ids', a), start_time='08:00', end_time='12:00') == never
    assert said('workload_limit', [everyone, line('max', 4, 'medium', settings=WEEK, who=one('person_ids', a))], people) == never  # advice beside a must
    assert said('workload_limit', [line('max', 2, settings=WEEK, where=one('location_ids', SITE)), line('max', 4, settings=WEEK, where=one('location_ids', ROOM))], people) == never
    assert said('people_per_session', [line('min', 3), line('min', 1, where=one('service_ids', clinic))], people) == {2: {'min': [1]}}
    assert said('people_per_session', [line('max', 2), line('max', 3, where=one('service_ids', clinic))], people) == never
    assert said('workload_limit', [everyone, line('max', 2, settings=WEEK, where=one('service_ids', clinic))], people) == never  # the same number inside the wider line
    staffing = {**line('min', 1), 'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 4, 'level': 'mandatory'}}, 'where': one('service_ids', clinic)}
    assert said('people_per_session', [line('min', 2), line('max', 3), staffing], people) == {3: {'max': [2], 'min': [1]}}
    # Behind one line for one person and behind another for the next.
    assert said('workload_limit', [everyone, line('max', 1, settings=WEEK, who=one('person_ids', a)), line('max', 4, settings=WEEK, where=one('service_ids', clinic))], people) == {3: {'max': [2, 1]}}
    # Not of a session: its people are counted together.
    assert said('people_per_session', [line('max', 1, who=one('person_ids', a)), line('max', 1, who=one('person_ids', b, c)), line('max', 2, where=one('service_ids', clinic))], people) == {}
    assert said('duty_spacing', [line('min', 20), line('min', 8, who=one('person_ids', a))], people) == {2: {'min': [1]}}


def test_nothing_is_said_where_the_line_has_an_effect_or_that_is_not_certain(h):
    a, b, c = people = h.seed['people']
    clinic, other = h.seed['services'][:2]
    everyone = line('max', 2, settings=WEEK)
    quiet = {
        'an exception that wins': ('workload_limit', [everyone, line('max', 4, settings=WEEK, who=one('person_ids', a))]),
        'a tighter one': ('workload_limit', [everyone, line('max', 1, settings=WEEK, who=one('person_ids', a), where=one('service_ids', clinic))]),
        'only one of its two numbers': ('people_per_session', [line('max', 3), {**line('min', 1), 'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 4, 'level': 'mandatory'}}, 'where': one('service_ids', clinic)}]),
        'two that say the same': ('workload_limit', [line('max', 2, settings=WEEK, where=one('service_ids', clinic, other)), line('max', 2, settings=WEEK, where=one('service_ids', other, clinic))]),
        'the tighter one is advice': ('workload_limit', [line('max', 2, 'medium', settings=WEEK), line('max', 4, settings=WEEK, who=one('person_ids', a), where=one('service_ids', clinic))]),
        'the tighter one is replaced for this person': ('workload_limit', [everyone, line('max', 6, settings=WEEK, who=one('person_ids', a)),
                                                                           line('max', 4, settings=WEEK, who=one('person_ids', a), where=one('service_ids', clinic))]),
        'another clinic': ('workload_limit', [line('max', 2, settings=WEEK, where=one('service_ids', other)), line('max', 4, settings=WEEK, where=one('service_ids', clinic))]),
        'a room beside its site': ('workload_limit', [line('max', 2, settings=WEEK, where=one('location_ids', ROOM)), line('max', 4, settings=WEEK, where=one('location_ids', SITE))]),
        'more people than the tighter one': ('workload_limit', [line('max', 2, settings=WEEK, who=one('person_ids', a)), line('max', 4, settings=WEEK, where=one('service_ids', clinic))]),
        'it ends later': ('workload_limit', [{**everyone, 'ends_on': '2027-01-01'}, line('max', 4, settings=WEEK, where=one('service_ids', clinic))]),
        'a day beside a week': ('workload_limit', [everyone, line('max', 4, settings={'max_duties': {'window': 'day'}}, where=one('service_ids', clinic))]),
        'a minimum of another group': ('people_per_session', [line('min', 3), line('min', 1, who=one('person_ids', a))]),
        'no limit': ('workload_limit', [everyone, line('max', None, settings=WEEK, who=one('person_ids', a), where=one('service_ids', clinic))]),
    }
    assert {name: said(*case, people) for name, case in quiet.items()} == dict.fromkeys(quiet, {})


@pytest.mark.parametrize('seed', range(4))
def test_without_the_line_the_rota_check_says_the_same(h, rota, seed):
    """Random pairs and random rotas: a line said to have no effect finds nothing that the tighter one does not find as an error."""
    rng, people, clinics = random.Random(seed), h.seed['people'], h.seed['services'][:2]
    named = spoken = 0
    wheres = [None, one('service_ids', clinics[0]), one('service_ids', *clinics), one('location_ids', SITE), one('location_ids', ROOM),
              {'match': 'all', 'conditions': [*one('service_ids', clinics[0])['conditions'], *one('location_ids', ROOM)['conditions']]}]
    whos = [None, one('category_ids', h.seed['category']), one('person_ids', people[0]), one('person_ids', *people[:2])]
    for _ in range(160):
        entry, key, top = rng.choice([('workload_limit', 'max', 4), ('people_per_session', 'max', 3), ('people_per_session', 'min', 3), ('duty_spacing', 'min', 30)])
        lines = [line(key, rng.randint(1, top), 'mandatory' if entry != 'workload_limit' or rng.random() < .7 else 'medium', who=rng.choice(whos), where=rng.choice(wheres) if entry != 'duty_spacing' else None,
                      weekdays=rng.choice([list(range(7)), [0, 1, 2, 3, 4], [5, 6]]), **({'start_time': '08:00', 'end_time': '12:00'} if rng.random() < .15 else {}),
                      **({'settings': {'max_duties': {'window': rng.choice(['week', 'day'])}}} if entry == 'workload_limit' else {})) for _ in range(rng.choice([2, 2, 3]))]
        policy = rule(entry, lines, 'd')
        pairs = without_effect(policy, reach(policy, people), PLACES)
        if not pairs:
            continue
        named += 1
        n, first = next(iter(pairs.items()))
        behind = sorted({k for ks in first.values() for k in ks})
        for _ in range(3):
            data = with_shifts(rota, [(rng.randint(4, 14), rng.choice([8, 13, 18]), rng.choice(clinics), rng.choice([SITE, ROOM, ELSEWHERE]), rng.sample(people, rng.randint(1, 3)))
                                      for _ in range(9)])
            alone = found(data, entry, [lines[n]])
            rest = [row for at, row in enumerate(lines) if at != n]
            assert found(data, entry, lines, errors=True) == found(data, entry, rest, errors=True), (entry, lines)
            assert alone <= found(data, entry, [lines[k] for k in behind], errors=True), (entry, lines)
            spoken += bool(alone)
    assert named > 15 and spoken > 5


def test_the_check_says_it_once_on_the_line(h):
    a = h.seed['people'][0]
    lines = [line('max', 2, settings=WEEK), line('max', 4, settings=WEEK, who=one('person_ids', a), weekdays=[0, 1, 2, 3, 4])]
    found = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check', json={'catalogue_version': 2, 'lines': lines}).json()
    assert [(w['kind'], w['line_id'], w['other_id'], w['behind'], w['message']) for w in found['warnings']] == [
        ('no_effect', lines[1]['id'], lines[0]['id'], [lines[0]['id']], 'Line 2 (max 4) has no effect today: line 1 (max 2) already holds wherever it does')]
    # Rest of one person below the rest of all is said already, as weaker.
    rest = [line('min', 20), line('min', 8, who=one('person_ids', a))]
    found = h.client('coordinator').post('/api/rules/catalogue/duty_spacing/check', json={'catalogue_version': 2, 'lines': rest}).json()
    assert [w['kind'] for w in found['warnings']] == ['weaker']
