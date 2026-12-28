"""A line that a tighter must always comes before is said to be covered: without it the rota check allows and forbids the same,
as strictly, and only the line's own findings go."""
import copy
import json
import random
import uuid
from collections import Counter
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import independence, rule_catalogue
from packages.contracts.schemas import PolicyDefinition
from packages.domain import rule_no_effect
from packages.domain.rule_no_effect import covered_words, last_change, settled, without_effect
from packages.domain.time import local_midnight
from packages.domain.validation import evaluate, finding_observations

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
    data['locations'].update({place: {**copy.deepcopy(booked), 'id': place, 'name': 'Synthetic place', 'parent_id': above, 'capacity': 1000} for place, above in PLACES.items()})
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


STRENGTHS = ('low', 'medium', 'high')
# Where a line may also be advice, or take its strength from a broader one.
ADVISED = ('workload_limit', 'days_in_a_row')


def listed(data, entry, lines):
    """What the rota check finds for each of these lines, also where it folds several broken lines of a rule into one finding:
    [(the line's id, the finding, all it says apart from which line says it)]."""
    policy, out = rule(entry, lines, data['department_id'] if 'department_id' in data else data['workspace']['department_id']), []
    for f in finding_observations(evaluate({**copy.deepcopy(data), 'policies': [policy]})):
        if f.get('rule_id') == policy['id']:
            detail = dict(f.get('detail') or {})
            owner = lines[detail.pop('line')]['id']
            detail.pop('slot', None)
            out.append((owner, f, json.dumps({**{k: v for k, v in f.items() if k not in ('message', 'finding_key')}, 'detail': detail}, sort_keys=True, default=str)))
    return out


def weight(f):
    return len(STRENGTHS) if f['severity'] == 'error' else STRENGTHS.index((f.get('detail') or {}).get('rule_strength', 'medium'))


def assert_covered(data, entry, lines, away):
    """`away`: the ids of the lines taken away. (a) The verdict stays: whatever one of them forbids, another line forbids of the same
    person or session at that time, at least as strictly. (b) Only their own findings go: all others are the same, word for word."""
    before, after = listed(data, entry, lines), listed(data, entry, [row for row in lines if row['id'] not in away])
    others = [row for row in before if row[0] not in away]
    assert Counter((owner, says) for owner, _, says in others) == Counter((owner, says) for owner, _, says in after), (entry, lines, away)
    for owner, f, _ in before:
        assert owner not in away or any(g.get('person_id') == f.get('person_id') and (f.get('person_id') or g.get('shift_id') == f.get('shift_id'))
                                        and g['start'] < f['end'] and f['start'] < g['end'] and weight(g) >= weight(f) for _, g, _ in others), (entry, lines, away, f)
    return len(before) - len(others)


def test_the_cases_the_audit_found_silent(h):
    a, b, c = people = h.seed['people']
    clinic, other = h.seed['services'][:2]
    everyone = line('max', 2, settings=WEEK)
    looser = lambda **more: said('workload_limit', [everyone, line('max', 4, settings=WEEK, **more)], people)  # noqa: E731
    never = {2: {'max': [1]}}
    # An exception is never covered, though the line it replaces is: without it that line would list its own findings again.
    assert said('workload_limit', [everyone, line('max', 3, settings=WEEK, where=one('service_ids', clinic)), line('max', 4, settings=WEEK, who=one('person_ids', a), where=one('service_ids', clinic))], people) == {2: {'max': [1]}}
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
        'an exception that lifts a tighter line, though a third one holds': ('workload_limit', [line('max', 1, settings=WEEK, where=one('service_ids', clinic)),
                                                                                             line('max', 4, settings=WEEK, who=one('person_ids', a), where=one('service_ids', clinic)), line('max', 3, settings=WEEK)]),
        # Only a line of another place, which nobody proves to be around the clinic, hides today that the rank's 4 would hold again.
        'an exception to a rank, caught today by a line of another place': ('workload_limit', [
            line('max', 5, settings=WEEK), line('max', 4, settings=WEEK, who=one('category_ids', h.seed['category']), where=one('service_ids', clinic)),
            line('max', 5, settings=WEEK, who=one('person_ids', a), where=one('service_ids', clinic)), line('max', 4, settings=WEEK, where=one('location_ids', SITE))]),
        'another line takes its strength from it': ('workload_limit', [line('max', 1, 'medium', settings=WEEK, where=one('service_ids', clinic)), line('max', 4, settings=WEEK, who=one('category_ids', h.seed['category']), where=one('service_ids', clinic)),
                                                                       line('max', 3, None, settings=WEEK, who=one('person_ids', a), where=one('service_ids', clinic)), line('max', 4, settings=WEEK)]),
        'another clinic': ('workload_limit', [line('max', 2, settings=WEEK, where=one('service_ids', other)), line('max', 4, settings=WEEK, where=one('service_ids', clinic))]),
        'a room beside its site': ('workload_limit', [line('max', 2, settings=WEEK, where=one('location_ids', ROOM)), line('max', 4, settings=WEEK, where=one('location_ids', SITE))]),
        'more people than the tighter one': ('workload_limit', [line('max', 2, settings=WEEK, who=one('person_ids', a)), line('max', 4, settings=WEEK, where=one('service_ids', clinic))]),
        'it ends later': ('workload_limit', [{**everyone, 'ends_on': '2027-01-01'}, line('max', 4, settings=WEEK, where=one('service_ids', clinic))]),
        'a day beside a week': ('workload_limit', [everyone, line('max', 4, settings={'max_duties': {'window': 'day'}}, where=one('service_ids', clinic))]),
        'a minimum of another group': ('people_per_session', [line('min', 3), line('min', 1, who=one('person_ids', a))]),
        # Rest: the longer one holds on some days, hours or places only, so elsewhere the wider line decides.
        'a longer rest on some weekdays': ('duty_spacing', [line('min', 20, weekdays=[0, 1, 2, 3, 4]), line('min', 8, who=one('person_ids', a))]),
        'a longer rest at some hours': ('duty_spacing', [line('min', 20, start_time='22:00', end_time='06:00'), line('min', 8, who=one('person_ids', a))]),
        'a longer rest at one clinic': ('duty_spacing', [line('min', 20, where=one('service_ids', clinic)), line('min', 8, who=one('person_ids', a))]),
        'a longer rest at one place': ('duty_spacing', [line('min', 20, where=one('location_ids', ROOM)), line('min', 8, who=one('person_ids', a))]),
        'no limit': ('workload_limit', [everyone, line('max', None, settings=WEEK, who=one('person_ids', a), where=one('service_ids', clinic))]),
    }
    assert {name: said(*case, people) for name, case in quiet.items()} == dict.fromkeys(quiet, {})


def test_an_exception_is_never_covered_even_where_a_third_line_forbids_as_much(h, rota):
    """Without it the line it replaces holds for these people again, and the rota check lists a finding of that line."""
    a, b, c = people = h.seed['people']
    clinic, day = h.seed['services'][0], {'settings': {'max_duties': {'window': 'day'}}}
    at = one('service_ids', clinic)
    per_day = [line('max', 2, where=at, **day), line('max', 2, who=one('person_ids', a), where=at, **day), line('max', 2, **day)]
    in_a_row = [line('max', 1, where=at), line('max', 4, None, who=one('category_ids', h.seed['category']), where=at), line('max', 1)]
    shifts = {'workload_limit': [(5, hour, clinic, ROOM, [a]) for hour in (8, 13, 18)], 'days_in_a_row': [(day, 8, clinic, ROOM, [b]) for day in (4, 5)]}
    # Per day line 1 is behind line 3 for everybody else. In a row it decides for nobody, and lends its strength to the blank one.
    for entry, lines, covered in (('workload_limit', per_day, {1: {'max': [3]}}), ('days_in_a_row', in_a_row, {})):
        assert said(entry, lines, people) == covered, entry  # never the exception, line 2
        data = with_shifts(rota, shifts[entry])
        with_it, without = ({owner for owner, _, _ in listed(data, entry, rows)} for rows in (lines, [lines[0], lines[2]]))
        assert lines[0]['id'] not in with_it and lines[0]['id'] in without, entry
        assert lines[2]['id'] in with_it, entry


def test_a_line_is_covered_only_if_that_holds_on_each_of_its_days(h):
    a, b, c = people = h.seed['people']
    clinic, rank = h.seed['services'][0], h.seed['category']
    at = one('service_ids', clinic)

    def covered(lines, same_groups):
        policy = rule('workload_limit', lines, 'd')
        return without_effect(policy, reach(policy, people), PLACES, same_groups)
    # One person beside a rank: only while that person has the rank all the time. Beside everyone it does not matter.
    beside_rank = [line('max', 2, settings=WEEK, who=one('category_ids', rank)), line('max', 4, settings=WEEK, who=one('person_ids', a), where=at)]
    assert covered(beside_rank, {a, b, c}) == {1: {'max': [0]}} and covered(beside_rank, {b, c}) == {}
    assert covered([line('max', 2, settings=WEEK), beside_rank[1]], set()) == {1: {'max': [0]}}
    # What a more specific line takes from it counts only while that line lasts.
    third = [line('max', 4, settings=WEEK, where=at), line('max', 3, settings=WEEK, who=one('person_ids', b, c))]
    assert covered([*third, line('max', 5, settings=WEEK, who=one('person_ids', a), where=at)], None) == {0: {'max': [1]}}
    assert covered([*third, line('max', 5, settings=WEEK, who=one('person_ids', a), where=at, ends_on='2027-01-01')], None) == {}
    # A line of one calendar entry holds only on its days.
    entry = {'calendar_entry_id': '00000000-0000-4000-8000-0000000000e1'}
    tight, loose = line('max', 2, settings=WEEK), line('max', 4, settings=WEEK, where=at)
    assert covered([{**tight, **entry}, loose], None) == {} and covered([tight, {**loose, **entry}], None) == {1: {'max': [0]}}


def test_a_blank_strength_covers_nothing_unless_its_kind_always_must_hold(h):
    """A blank takes the strength of a broader line, which may be a must for one person and advice for another, or on one day."""
    a, b, c = people = h.seed['people']
    clinic, rank = h.seed['services'][0], h.seed['category']
    loose = line('max', 4, settings=WEEK, who=one('person_ids', a), where=one('service_ids', clinic))
    blank = line('max', 2, None, settings=WEEK, who=one('category_ids', rank))
    for name, broader in {'under a must': [line('max', 5, settings=WEEK)], 'under dated advice': [line('max', 5, 'medium', settings=WEEK, ends_on='2026-12-01'), line('max', 5, settings=WEEK)],
                          "with a rank's advice between": [line('max', 5, settings=WEEK), line('max', 3, 'low', settings=WEEK, who=one('category_ids', rank))], 'alone': []}.items():
        lines = [*broader, blank, loose]
        assert len(lines) - 1 not in {n - 1 for n in said('workload_limit', lines, people)}, name
        written = [*broader, {**blank, 'numbers': {'max': {'value': 2, 'level': 'mandatory'}}}, loose]
        assert said('workload_limit', written, people)[len(lines)] == {'max': [len(lines) - 1]}, name
    # One person's blank limit takes its strength from the rank's advice, so it does not replace the must of everyone: that one
    # still decides for this person, though everybody else has a tighter line.
    at = one('service_ids', clinic)
    everyone, ranked, own, others = (line('max', value, level, settings=WEEK, **more) for value, level, more in (
        (4, None, {'where': at}), (6, 'medium', {'who': one('category_ids', rank), 'where': at}), (5, None, {'who': one('person_ids', a), 'where': at}),
        (3, 'mandatory', {'who': one('person_ids', b, c)})))
    assert 1 not in said('workload_limit', [everyone, ranked, own, others], people)
    musts = [{**row, 'numbers': {'max': {**row['numbers']['max'], 'level': 'mandatory'}}} for row in (everyone, own)]
    assert said('workload_limit', [musts[0], ranked, musts[1], others], people)[1] == {'max': [4]}  # a must beside a must is replaced for good
    # Rest is a safety line whatever is written: it must hold for everyone, always.
    assert said('duty_spacing', [line('min', 20, None), line('min', 8, who=one('person_ids', a))], people) == {2: {'min': [1]}}


def test_people_whose_groups_change_in_the_time_are_not_settled():
    def at(day):
        return local_midnight(day, 'Europe/Berlin')

    def row(person, starts_on, ends_on=None, **what):
        return {'person_id': person, 'starts_on': starts_on, 'ends_on': ends_on, **what}
    data = {'organisation': {'timezone': 'Europe/Berlin'}, 'people': {p: {} for p in ('joins', 'leaves', 'stays', 'nothing', 'rank ends')},
            'categories': {'old': {'starts_on': '2020-01-01', 'ends_on': '2026-10-20'}},
            'memberships': [row('joins', '2026-10-05'), row('leaves', '2020-01-01', '2026-10-09'), row('rank ends', '2020-01-01', category_id='old')],
            'rotations': [row('stays', '2020-01-01', '2026-10-31'), row('stays', '2026-10-01')]}
    assert settled(data, at('2026-10-01'), at('2026-10-31')) == {'stays', 'nothing'}  # a rank that ends itself changes who holds it
    assert settled(data, at('2026-10-05'), at('2026-10-06')) == set(data['people'])
    assert last_change(data, at('2026-10-01'), at('2027-01-01')) == at('2026-10-31')
    assert last_change(data, at('2026-11-01'), at('2027-01-01')) == at('2026-11-01')


def test_the_sentence_is_one_and_the_same_everywhere():
    lines = [line('max', 2), line('min', 3), line('max', 1.5), line('max', 0)]
    said = [covered_words(lines, behind) for behind in ({'max': [0]}, {'min': [1]}, {'max': [0, 2]}, {'max': [0], 'min': [1]}, {'max': [3]})]
    assert said == ['Covered by line 1: at most 2 is always reached first', 'Covered by line 2: at least 3 always asks for as much',
                    'Covered by line 1 and line 3: at most 2 and at most 1.5 are always reached first', 'Covered by line 1 and line 2: at most 2 and at least 3 always come first',
                    'Covered by line 4: not allowed at all']


@pytest.mark.parametrize('seed', range(4))
def test_without_a_covered_line_the_verdict_stays_and_only_its_own_findings_go(h, rota, seed):
    """Random rules on random rotas: each covered line taken away alone, then all of them at once."""
    rng, people, clinics = random.Random(seed), h.seed['people'], h.seed['services'][:2]
    named = spoken = several = 0
    wheres = [None, one('service_ids', clinics[0]), one('service_ids', *clinics), one('location_ids', SITE), one('location_ids', ROOM),
              {'match': 'all', 'conditions': [*one('service_ids', clinics[0])['conditions'], *one('location_ids', ROOM)['conditions']]}]
    whos = [None, one('category_ids', h.seed['category']), one('person_ids', people[0]), one('person_ids', *people[:2])]
    for _ in range(90):
        entry, key, top = rng.choice([('workload_limit', 'max', 4), ('people_per_session', 'max', 3), ('people_per_session', 'min', 3), ('duty_spacing', 'min', 30), ('days_in_a_row', 'max', 4)])
        lines = [line(key, rng.randint(1, top), 'mandatory' if entry not in ADVISED else rng.choice(['mandatory'] * 6 + ['medium'] * 3 + [None]), who=rng.choice(whos), where=rng.choice(wheres) if entry != 'duty_spacing' else None,
                      weekdays=rng.choice([list(range(7)), [0, 1, 2, 3, 4], [5, 6]]), **({'start_time': '08:00', 'end_time': '12:00'} if rng.random() < .15 else {}),
                      **({'settings': {'max_duties': {'window': rng.choice(['week', 'day'])}}} if entry == 'workload_limit' else {})) for _ in range(rng.choice([2, 2, 3]))]
        if rng.random() < .4:
            # Chance rarely makes it: a line at one place, an exception to it there, and a third line around both, whose number is
            # often between theirs. Then the exception looks idle and still holds the first line back.
            place, shared = rng.choice(wheres[1:]) if entry != 'duty_spacing' else None, {k: v for k, v in lines[0].items() if k == 'settings'}
            tight, between, loose = sorted((rng.randint(1, top) for _ in range(3)), reverse=key == 'min')
            strength = lambda: rng.choice(['mandatory', 'mandatory', None] if entry in ADVISED else ['mandatory'])  # noqa: E731
            lines = [line(key, tight if rng.random() < .8 else between, strength(), where=place, **shared), line(key, loose, strength(), where=place, who=rng.choice(whos[1:]), **shared),
                     line(key, between, **shared), *([line(key, loose, None, where=place, who=one('person_ids', people[0]), **shared)] if entry in ADVISED and rng.random() < .3 else [])]
        policy = rule(entry, lines, 'd')
        pairs = without_effect(policy, reach(policy, people), PLACES)
        if not pairs:
            continue
        named += 1
        ids = [lines[n]['id'] for n in pairs]
        for _ in range(3):
            data = with_shifts(rota, [(rng.randint(4, 14), rng.choice([8, 13, 18]), rng.choice(clinics), rng.choice([SITE, ROOM, ELSEWHERE]), rng.sample(people, rng.randint(1, 3)))
                                      for _ in range(9)])
            spoken += bool(assert_covered(data, entry, lines, {rng.choice(ids)}))
            if len(ids) > 1:
                several += bool(assert_covered(data, entry, lines, set(ids)))
    assert named > 15 and spoken > 5 and several > 2


@pytest.mark.parametrize('seed', range(5))
def test_a_covered_line_among_blank_strengths_changes_no_verdict(h, rota, seed):
    """Everyone's, a rank's and one person's limit at one place, most of them blank, beside a must around them: who takes a number
    from whom then hangs on the person."""
    rng, (a, b, c), clinics = random.Random(seed), h.seed['people'], h.seed['services'][:2]
    spoken = blank = 0
    while blank < 20:
        key, entry, week = 'max', rng.choice(ADVISED), {'settings': WEEK}
        same = {'where': rng.choice([one('service_ids', clinics[0]), one('location_ids', SITE)]), **(week if entry == 'workload_limit' else {})}
        strength = lambda: rng.choice([None, None, None, 'mandatory', 'medium'])  # noqa: E731
        lines = [line(key, rng.randint(1, 4), strength(), **same), line(key, rng.randint(1, 4), strength(), who=one('category_ids', h.seed['category']), **same),
                 line(key, rng.randint(1, 4), strength(), who=one('person_ids', a), **same),
                 line(key, rng.randint(1, 3), who=rng.choice([None, one('person_ids', b, c)]), **{k: v for k, v in same.items() if k != 'where'})]
        policy = rule(entry, lines, 'd')
        ids = [lines[n]['id'] for n in without_effect(policy, reach(policy, [a, b, c]), PLACES)]
        if not ids or all(number['level'] for row in lines for number in row['numbers'].values()):
            continue
        blank += 1
        for _ in range(2):
            data = with_shifts(rota, [(rng.randint(4, 9), rng.choice([8, 13, 18]), clinics[0], ROOM, [a, *rng.sample([b, c], rng.randint(0, 2))]) for _ in range(8)])
            spoken += bool(assert_covered(data, entry, lines, set(ids)))
    assert spoken > 5


def test_the_check_says_it_once_on_the_line(h):
    a = h.seed['people'][0]
    lines = [line('max', 2, settings=WEEK), line('max', 4, settings=WEEK, who=one('person_ids', a), weekdays=[0, 1, 2, 3, 4])]
    found = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check', json={'catalogue_version': 2, 'lines': lines}).json()
    assert [(w['kind'], w['line_id'], w['other_id'], w['behind'], w['message']) for w in found['warnings']] == [
        ('no_effect', lines[1]['id'], lines[0]['id'], [lines[0]['id']], 'Covered by line 1: at most 2 is always reached first, as planned today')]
    # Rest of one person below the rest of all is said already, as weaker.
    rest = [line('min', 20), line('min', 8, who=one('person_ids', a))]
    found = h.client('coordinator').post('/api/rules/catalogue/duty_spacing/check', json={'catalogue_version': 2, 'lines': rest}).json()
    assert [w['kind'] for w in found['warnings']] == ['weaker']


NINE = [f'00000000-0000-4000-8000-0000000001{n:02}' for n in range(9)]


@pytest.mark.parametrize('case,tight,loose,found', [
    ('a named person behind the limit of everyone', [{}], {'who': NINE[:1]}, [1]),
    ('a named person behind a list that names them', [{'who': NINE[:3]}], {'who': NINE[1:2]}, [1]),
    ('a list behind one line for each of them', [{'who': [p]} for p in NINE[:3]], {'who': NINE[:3]}, [1, 2, 3]),
    ('a list of whom one has no other line', [{'who': [p]} for p in NINE[:2]], {'who': NINE[:3]}, None),
    ('everyone behind one line for each of them', [{'who': [p]} for p in NINE], {}, [*range(1, 10)]),
    ('everyone beside a line for each but one', [{'who': [p]} for p in NINE[1:]], {}, None),
    ('somebody else', [{'who': NINE[1:2]}], {'who': NINE[:1]}, None),
    ('the very same dates', [{'starts_on': '2026-10-05', 'ends_on': '2026-10-09'}], {'starts_on': '2026-10-05', 'ends_on': '2026-10-09'}, [1]),
    ('from the same day, a day longer', [{'starts_on': '2026-10-05', 'ends_on': '2026-10-10'}], {'starts_on': '2026-10-05', 'ends_on': '2026-10-09'}, [1]),
    ('to the same day, a day earlier', [{'starts_on': '2026-10-04', 'ends_on': '2026-10-09'}], {'starts_on': '2026-10-05', 'ends_on': '2026-10-09'}, [1]),
    ('a day too short', [{'starts_on': '2026-10-05', 'ends_on': '2026-10-08'}], {'starts_on': '2026-10-05', 'ends_on': '2026-10-09'}, None),
    ('a day too late', [{'starts_on': '2026-10-06', 'ends_on': '2026-10-09'}], {'starts_on': '2026-10-05', 'ends_on': '2026-10-09'}, None),
    ('over on the day the other begins', [{'starts_on': '2026-10-01', 'ends_on': '2026-10-05'}], {'starts_on': '2026-10-05', 'ends_on': '2026-10-09'}, None),
    ('no end beside no end', [{'starts_on': '2026-10-01'}], {'starts_on': '2026-10-05'}, [1]),
    ('no end beside an end', [{'starts_on': '2026-10-01', 'ends_on': '2027-10-01'}], {'starts_on': '2026-10-05'}, None),
    ('no beginning beside a beginning', [{'starts_on': '2026-10-01'}], {'ends_on': '2026-10-09'}, None),
    ('no dates around dates', [{}], {'starts_on': '2026-10-05', 'ends_on': '2026-10-09'}, [1]),
    ('the tightest of several, whatever begins first', [{'ends_on': '2026-10-09'}, {'starts_on': '2026-10-02'}, {}], {'starts_on': '2026-10-05', 'ends_on': '2026-10-09'}, [1]),
    ('the tightest that is long enough', [{'starts_on': '2026-10-06'}, {'ends_on': '2026-10-08'}, {'starts_on': '2026-10-05', 'ends_on': '2026-10-09'}], {'starts_on': '2026-10-05', 'ends_on': '2026-10-09'}, [3]),
])
@pytest.mark.parametrize('turned', (False, True))
def test_a_covering_line_is_found_by_whom_it_names_and_by_its_dates(case, tight, loose, found, turned):
    """`tight` allow 1, 2, 3 ... of rest hours less than each other and `loose` the least; safety lines never give way to each other."""
    rows = [*({'value': 40 - n, **row} for n, row in enumerate(tight)), {'value': 8, **loose}]
    lines = [line('min', row['value'], **{k: v for k, v in row.items() if k.endswith('_on')}, **({'who': one('person_ids', *row['who'])} if 'who' in row else {})) for row in rows]
    order = [*range(len(lines))][::-1 if turned else 1]
    policy = rule('duty_spacing', [lines[n] for n in order], 'd')
    frozen = copy.deepcopy(policy)
    got = without_effect(policy, reach(policy, NINE)).get(order.index(len(lines) - 1))
    assert (got and sorted(order[k] + 1 for k in got['min'])) == found
    assert policy == frozen


def test_dates_outside_those_of_the_rule_are_compared_as_before():
    """The rule begins in 2020: a line that was over by then has no day left, and still lies in the dates of the other."""
    lines = [line('min', 20), line('min', 8, who=one('person_ids', NINE[0]), starts_on='2018-01-01', ends_on='2019-01-01')]
    for order in (lines, lines[::-1]):
        policy = rule('duty_spacing', order, 'd')
        assert without_effect(policy, reach(policy, NINE)) == {order.index(lines[1]): {'min': [order.index(lines[0])]}}
    assert rule_no_effect._holding([('5', '3'), ('1', '4'), ('1', '9'), ('2', '9'), ('4', '9')]) == {
        ('5', '3'): [('1', '9'), ('1', '4'), ('2', '9'), ('4', '9'), ('5', '3')], ('1', '9'): [('1', '9')], ('1', '4'): [('1', '9'), ('1', '4')],
        ('2', '9'): [('1', '9'), ('2', '9')], ('4', '9'): [('1', '9'), ('2', '9'), ('4', '9')]}


@pytest.mark.parametrize('shape', ('a person each', 'a day each'))
def test_a_thousand_lines_are_not_each_compared_with_all(monkeypatch, shape):
    """No two of these share a person, or a day: none is covered, and that is known without going through a million pairs."""
    people = [str(uuid.UUID(int=n + 1)) for n in range(1000)]
    first = datetime(2026, 1, 1).date()
    more = ({'who': one('person_ids', people[n])} if shape == 'a person each' else {'starts_on': str(first + timedelta(days=n)), 'ends_on': str(first + timedelta(days=n + 1))} for n in range(1000))
    policy = rule('duty_spacing', [line('min', 8, **row) for row in more], 'd')
    looked, merge = [], rule_no_effect.merge
    monkeypatch.setattr(rule_no_effect, 'merge', lambda *rows: (looked.append(1) or row for row in merge(*rows)))
    assert without_effect(policy, reach(policy, people)) == {}
    assert len(looked) == 1000  # each finds only itself


@pytest.mark.parametrize('rows,maybe', [
    # (whom it names, first day, last day not included); all is read from day 1 to day 9.
    ([(None, 1, 9), ('a', 1, 9)], [1]),  # the others have no line but everyone's
    ([('a', 1, 9), ('b', 1, 9)], []),
    ([('ab', 1, 9), ('a', 1, 9), ('b', 1, 9)], [0, 1, 2]),
    ([('abc', 1, 9), ('a', 1, 9), ('b', 1, 9)], [1, 2]),
    ([('a', 1, 5), ('a', 5, 9)], []),  # one ends as the other begins
    ([('a', 1, 6), ('a', 5, 9)], [0, 1]),
    ([(None, 1, 5), (None, 5, 9)], []),
    ([(None, 1, 5), ('a', 5, 9), ('b', 4, 9)], [2]),
    ([('a', None, 9), ('a', 8, None), ('b', None, None)], [0, 1]),
    ([('', 1, 9), ('a', 1, 9)], [0]),  # reaches nobody
])
def test_only_lines_that_share_a_day_with_others_for_all_their_people_are_asked_about(rows, maybe):
    day = lambda n: n and f'2026-10-{n:02}'  # noqa: E731
    lines = [line('max', 3, **({} if who is None else {'who': one('person_ids', *who or 'z')}), **{key: day(n) for key, n in (('starts_on', a), ('ends_on', b)) if n}) for who, a, b in rows]
    policy = {'definition': {'rule': {'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2, 'settings': {}, 'lines': lines}}}
    first = datetime(2026, 10, 1).date()
    near = {'data': {'organisation': {'timezone': 'UTC'}}, 'first': first, 'a': local_midnight(first, 'UTC'), 'b': local_midnight(first + timedelta(days=1), 'UTC'),
            'would': {row['id']: set('abc' if who is None else who) for row, (who, _, _) in zip(lines, rows)}}
    assert rule_catalogue._maybe_covered(policy, near, {}, first) == maybe
    # A line that takes a number from a broader one is not asked about, but still covers others.
    assert rule_catalogue._maybe_covered(policy, near, {(0, 'max'): [1]}, first) == [n for n in maybe if n != 1]


def checked(h, lines, entry='workload_limit'):
    response = h.client('coordinator').post(f'/api/rules/catalogue/{entry}/check', json={'catalogue_version': 2, 'lines': lines})
    assert response.status_code == 200 and response.json()['issues'] == [], response.text
    return response.json()


def covered_in(found):
    return {w['line_id'] for w in found['warnings'] if w['kind'] == 'no_effect'}


@pytest.fixture
def after(h):
    """A day so many days from today, as the check counts it."""
    with transaction(h.app.state.engine) as db:
        today = independence.today(db, h.seed['department_id'])
    return lambda days: today + timedelta(days=days)


def test_this_hint_reads_the_people_again_only_for_who_joins_later(h, after, monkeypatch):
    """The check has read them from the same day on. Only dated records can be new after that, and only a new person needs the whole read."""
    from apps.api.services import policies
    a, b = h.seed['people'][:2]
    own = line('max', 4, settings=WEEK, who=one('person_ids', a), where=one('service_ids', h.seed['services'][0]))
    lines, read, reached = [line('max', 2, settings=WEEK), own], [], []
    people, reach_of = policies.people_data, rule_catalogue._reach
    monkeypatch.setattr(policies, 'people_data', lambda *args, **more: read.append(1) or people(*args, **more))
    monkeypatch.setattr(rule_catalogue, '_reach', lambda *args, **more: reached.append(1) or reach_of(*args, **more))

    def asked():
        read.clear(), reached.clear()
        assert covered_in(checked(h, lines)) == {own['id']}
        return len(read), len(reached)
    assert asked() == (1, 1)
    # A limit for everyone and a person's own number instead of it, as most rules are: no line could be covered, so nothing is asked.
    hint = rule_catalogue._on_every_day
    monkeypatch.setattr(rule_catalogue, '_on_every_day', lambda *args: pytest.fail('nothing to ask'))
    assert covered_in(checked(h, [lines[0], line('max', 1, settings=WEEK, who=one('person_ids', a))])) == set()
    monkeypatch.setattr(rule_catalogue, '_on_every_day', hint)
    with transaction(h.app.state.engine) as db:  # somebody else's rank ends: the same people, on more days
        for row in db.scalars(select(m.Membership).where(m.Membership.person_id == b)):
            row.ends_on = after(30)
    assert asked() == (1, 2)
    with transaction(h.app.state.engine) as db:  # and now they join only then
        for row in db.scalars(select(m.Membership).where(m.Membership.person_id == b)):
            row.starts_on, row.ends_on = after(30), None
    assert asked() == (2, 2)


def test_a_line_is_not_covered_when_its_person_leaves_the_rank_later(h, after):
    """The rank's limit comes first today. From the day this person has another rank only their own line limits them."""
    a, clinic = h.seed['people'][0], h.seed['services'][0]
    own = line('max', 4, settings=WEEK, who=one('person_ids', a), where=one('service_ids', clinic))
    lines = [line('max', 2, settings=WEEK, who=one('category_ids', h.seed['category'])), own]
    assert covered_in(checked(h, lines)) == {own['id']}  # nothing is planned to change
    with transaction(h.app.state.engine) as db:
        for row in db.scalars(select(m.Membership).where(m.Membership.person_id == a)):
            row.ends_on = after(30)
        db.add(m.Membership(person_id=a, department_id=h.seed['department_id'], category_id=h.seed['trainee_category'], starts_on=after(30)))
    found = checked(h, lines)
    assert covered_in(found) == set()
    # It holds whatever rank this person has when the tighter line is everyone's.
    assert covered_in(checked(h, [line('max', 2, settings=WEEK), own])) == {own['id']}
    # A line that ends before that day is covered too, but every planned change is read as one time: nothing is said, never too much.
    assert covered_in(checked(h, [lines[0], {**own, 'ends_on': str(after(20))}])) == set()


def test_a_line_is_not_covered_when_the_rank_itself_ends_later(h, after):
    a, clinic = h.seed['people'][0], h.seed['services'][0]
    own = line('max', 4, settings=WEEK, who=one('person_ids', a), where=one('service_ids', clinic))
    lines = [line('max', 2, settings=WEEK, who=one('category_ids', h.seed['category'])), own]
    with transaction(h.app.state.engine) as db:
        db.get(m.Category, h.seed['category']).ends_on = after(30)
    assert covered_in(checked(h, lines)) == set()


def test_a_line_is_not_covered_when_an_exception_begins_after_the_other_dated_lines(h, after):
    """Everyone's 2 comes before this person's 4 until their own 6 begins; the check's other hints read an earlier window."""
    a, b = h.seed['people'][:2]
    at = one('service_ids', h.seed['services'][0])
    own = line('max', 4, settings=WEEK, who=one('person_ids', a), where=at)
    dated = line('max', 3, settings=WEEK, who=one('person_ids', b), where=at, starts_on=str(after(30)), ends_on=str(after(60)))
    later = line('max', 6, settings=WEEK, who=one('person_ids', a), starts_on=str(after(60)))
    everyone = line('max', 2, settings=WEEK)
    assert covered_in(checked(h, [everyone, own, dated])) == {own['id'], dated['id']}
    assert covered_in(checked(h, [everyone, later, own, dated])) == {dated['id']}


def test_only_this_hint_reads_every_day_and_only_when_two_lines_could_cover(h, after, monkeypatch):
    a, b = h.seed['people'][:2]
    asked, read = [], rule_catalogue._on_every_day
    monkeypatch.setattr(rule_catalogue, '_on_every_day', lambda *args: asked.append(1) or read(*args))
    exception = [line('max', 2, settings=WEEK, who=one('category_ids', h.seed['category'])), line('max', 4, settings=WEEK, who=one('person_ids', a, b))]
    before = checked(h, exception)
    assert asked == [] and [row['people'] for row in before['overlaps']] == [2]
    with transaction(h.app.state.engine) as db:  # leaves the rank next month: today both are still in it
        for row in db.scalars(select(m.Membership).where(m.Membership.person_id == a)):
            row.ends_on = after(30)
    assert checked(h, exception) == before and asked == []
    checked(h, [*exception, line('max', 5, settings=WEEK, who=one('person_ids', b), weekdays=[0, 1])])
    assert asked == [1]  # once for the whole rule


def test_a_copy_beside_a_covered_line_only_moves_the_numbers(h):
    """The hint reads the lines without their copies and counts them as they were sent."""
    a, b = h.seed['people'][:2]
    at = one('service_ids', h.seed['services'][0])
    third, everyone, own = lines = [line('max', 1, settings=WEEK, who=one('person_ids', b), where=at), line('max', 2, settings=WEEK),
                                    line('max', 4, settings=WEEK, who=one('person_ids', a), where=at)]

    def hint(sent):
        response = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check', json={'catalogue_version': 2, 'lines': sent})
        assert response.status_code == 200 and len(response.json()['duplicates']) == len(sent) - len(lines), response.text
        [found] = [w for w in response.json()['warnings'] if w['kind'] == 'no_effect']
        assert sent[found['line']]['id'] == found['line_id'] and sent[found['other']]['id'] == found['other_id'] == found['behind'][0]
        assert found['message'] == f"Covered by line {found['other'] + 1}: at most 2 is always reached first, as planned today"
        # The line editor's "line N" counts the same way.
        relations = response.json()['relations']
        assert relations and all(sent[said['line_no'] - 1]['id'] == said['line_id'] for said in relations.values())
        return found['line_id'], found['other_id']
    assert hint(lines) == (own['id'], everyone['id'])
    for place in range(4):
        assert hint([*lines[:place], {**third, 'id': str(uuid.uuid4())}, *lines[place:]]) == (own['id'], everyone['id']), place
    # Of two alike that are both new, the first stands: it is the one that covers.
    first = {**everyone, 'id': str(uuid.uuid4())}
    assert hint([first, *lines]) == (own['id'], first['id'])
