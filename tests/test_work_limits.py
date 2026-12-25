"""Who a mandatory rest or hours limit holds for (packages/domain/work_limits.py), judged by the real check: a person
said to be covered gets a must-fix for too much work on every day, in every duty type and at every clinic."""
import logging
import random
import uuid
from datetime import date, timedelta

import pytest

from packages.contracts.schemas import PolicyDefinition, TypeDefinition
from packages.domain.conditions import active_rules
from packages.domain.time import aware
from packages.domain.validation import evaluate
from packages.domain.work_limits import WorkLimits, rota_work_limits

from .test_rule_lines import line, rule

FIRST = date(2026, 10, 5)
DAYS = [FIRST + timedelta(days=n) for n in range(6)]
LAST = str(FIRST + timedelta(days=6))
SENIOR, JUNIOR, CARE, SKILL = (f'00000000-0000-4000-8000-00000000000{n}' for n in range(1, 5))
WARD, NIGHT, NORTH, SOUTH = (f'00000000-0000-4000-8000-00000000001{n}' for n in range(1, 5))
# By what a rule can ask of them: their rank (kept, changed, begun, ended), a tag, a programme, a skill (for one clinic).
PEOPLE = [f'00000000-0000-4000-8000-0000000001{n:02}' for n in range(9)]
SEN, JUN, CHANGES, JOINS, LEAVES, TAGGED, TRAINEE, SKILLED, SKILLED_NORTH = PEOPLE


def member(person, rank, first='2020-01-01', last=None):
    return {'person_id': person, 'department_id': 'd', 'category_id': rank, 'starts_on': first, 'ends_on': last}


def world(policies):
    definition = TypeDefinition.model_validate({'requirements': [{'minimum': 1, 'maximum': 1}]}).model_dump(mode='json')
    types = {t: {'id': t, 'department_id': 'd', 'active': True, 'revision': 1, 'name': t, 'definition': definition}
             for t in (WARD, NIGHT)}
    return {'organisation': {'id': 'o', 'timezone': 'Etc/GMT-2', 'week_start': 0}, 'department_ids': ['d'],
            'workspace': {'id': 'w', 'department_id': 'd', 'status': 'draft', 'starts_on': str(FIRST), 'ends_on': LAST},
            'people': {p: {'id': p, 'active': True, 'tags': ['night team'] if p == TAGGED else []} for p in PEOPLE},
            'types': types, 'categories': {SENIOR: {'active': True}, JUNIOR: {'active': True}},
            'capabilities': {SKILL: {'active': True, 'name': 'Skill'}},
            'programmes': {CARE: {'active': True, 'starts_on': '2020-01-01', 'ends_on': None}},
            'cohorts': {}, 'rotation_types': {}, 'rotations': [], 'location_types': {'room': {'id': 'room', 'active': True, 'name': 'Room'}},
            'locations': {'place': {'id': 'place', 'name': 'Room 1', 'active': True, 'department_id': 'd', 'parent_id': None, 'capacity': 999,
                                    'type_id': 'room', 'location_type_id': 'room'}}, 'mentorships': [],
            'services': {c: {'id': c, 'name': c, 'active': True, 'department_id': 'd'} for c in (NORTH, SOUTH)},
            'memberships': [*(member(p, SENIOR) for p in (SEN, TAGGED, TRAINEE, SKILLED, SKILLED_NORTH)), member(JUN, JUNIOR),
                            member(CHANGES, JUNIOR, last=str(DAYS[3])), member(CHANGES, SENIOR, str(DAYS[3])),
                            member(JOINS, JUNIOR, str(DAYS[2])), member(LEAVES, SENIOR, last=str(DAYS[4]))],
            'grants': [{'person_id': p, 'department_id': 'd', 'capability_id': SKILL, 'service_id': c, 'revoked': False,
                        'starts_on': '2020-01-01', 'ends_on': None} for p, c in ((SKILLED, None), (SKILLED_NORTH, NORTH))],
            'programme_memberships': [{'person_id': TRAINEE, 'programme_id': CARE, 'starts_on': '2020-01-01',
                                       'ends_on': str(DAYS[5])}],
            'eligibilities': [{'person_id': p, 'service_id': c, 'starts_on': '2020-01-01', 'ends_on': None}
                              for p in PEOPLE for c in (NORTH, SOUTH)], 'exceptions': [], 'availability': [], 'closures': [], 'date_sets': {}, 'tags': {}, 'policies': policies,
            'shifts': [], 'focus_ids': [], 'skip_coverage': True}


def policy(definition, **row):
    body = PolicyDefinition.model_validate(definition, context={'historical': True}).model_dump(mode='json')
    return {'id': str(uuid.uuid4()), 'revision': 1, 'name': 'Synthetic limit', 'kind': body['rule']['kind'],
            'department_id': 'd', 'status': 'active', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None, **row,
            'definition': body}


REST, HOURS = {'kind': 'min_rest', 'hours': 11}, {'kind': 'max_hours', 'hours': 1, 'window': 'day'}


def busy(data, typ, clinics, overtime=False):
    """Everybody works 04:00–11:30 and 12:00–14:00 on every day: too little rest and too many hours, each day alone."""
    shifts = []
    for person in PEOPLE:
        for day in DAYS:
            for a, b in (('04:00', '11:30'), ('12:00', '14:00')):
                start, end, ident = f'{day}T{a}:00+02:00', f'{day}T{b}:00+02:00', f'{person}/{day}/{a}'
                shifts.append({'id': ident, 'workspace_id': 'w', 'assignment_type_id': typ, 'location_id': 'place', 'start': start,
                    'end': end, 'service_ids': clinics, 'attributes': {}, 'locked': False, 'cancelled': False, 'revision': 1,
                    'type_revision': 1, 'type_snapshot': data['types'][typ],
                    'participants': [{'id': 'a' + ident, 'person_id': person, 'participation': 'staff', 'start': start, 'end': end,
                                      'supervisor_person_id': None, 'overtime': overtime, 'override_reason': ''}]})
    return {**data, 'shifts': shifts, 'focus_ids': [shift['id'] for shift in shifts]}


def day_of(finding):
    return str((aware(finding['start']) + timedelta(hours=2)).date())


def judged(data):
    """What the check itself says of each person: covered, without or partly, over the days they have a rank."""
    hit, ranked = {p: set() for p in PEOPLE}, {}
    duties = [*((typ, clinics) for typ in (WARD, NIGHT) for clinics in ([], [NORTH], [SOUTH])), (WARD, [], True), (NIGHT, [], True)]
    for n, duty in enumerate(duties):
        findings = evaluate(busy(data, *duty))['findings']
        unranked = {(f['person_id'], day_of(f)) for f in findings if f['code'] == 'NOT_ELIGIBLE'}
        for f in findings:
            if f['code'] in {'MIN_REST', 'MAX_HOURS'} and f['severity'] == 'error':
                hit[f['person_id']].add((n, day_of(f)))
        ranked = {p: {str(day) for day in DAYS} - {day for who, day in unranked if who == p} for p in PEOPLE}
    asked = {p: {(n, day) for n in range(len(duties)) for day in ranked[p]} for p in PEOPLE}
    return {p: 'covered' if asked[p] <= hit[p] else 'partly' if asked[p] & hit[p] else 'without' for p in PEOPLE}


def said(data):
    policies = active_rules(data['policies'], context=data)
    limits, states = WorkLimits({**data, 'policies': policies}, 'd', FIRST, LAST), {}
    for person in PEOPLE:
        got = limits.read(data, people=[person])
        states[person] = ('without' if not got['mandatory'] or got['without'] else 'partly' if got['partly'] else 'covered')
    return states


def who(field, *values, op='any'):
    return {'match': 'all', 'conditions': [{'field': field, 'op': op, 'values': list(values)}]}


def dates(rng):
    """Any whole days of the period, or no bound."""
    a, b = sorted(rng.sample(range(-1, 7), 2))
    return ({'starts_on': str(FIRST + timedelta(days=a))} if rng.random() < .5 else {}) | (
        {'ends_on': str(FIRST + timedelta(days=b))} if rng.random() < .5 else {})


WHO = [None, None, who('category_ids', SENIOR), who('category_ids', JUNIOR), who('category_ids', SENIOR, op='none'),
       who('category_ids', SENIOR, JUNIOR), who('person_ids', SEN), who('person_ids', SEN, JUN, op='none'),
       who('tags', 'night team'), who('programme_ids', CARE), who('programme_ids', CARE, op='none'),
       who('capability_ids', SKILL), who('capability_ids', SKILL, op='none')]
WHERE = [who('assignment_type_ids', WARD), who('assignment_type_ids', WARD, op='none'), who('assignment_type_ids', NIGHT, WARD),
         who('service_ids', NORTH), who('service_ids', NORTH, op='none')]


def generated(rng):
    """One rule of any stored form: its own scope, one number for each person, or the catalogue's lines."""
    form, some = rng.choice(['flat', 'personal', 'lines', 'lines', 'lines']), rng.random() < .3
    if form == 'flat':
        trees = [tree for tree in (rng.choice(WHO), rng.choice(WHERE) if some else None) if tree]
        scope = {'conditions': {'match': rng.choice(['all', 'any']), 'conditions': trees}} if trees else {}
        severity = 'mandatory' if rng.random() < .8 else 'advisory'
        body = HOURS if severity == 'advisory' or rng.random() < .5 else REST
        if rng.random() < .2:
            scope['weekdays'] = rng.choice([[0, 1, 2, 3, 4], [5, 6], [0, 2]])
        return policy({'rule': body, 'scope': scope, 'severity': severity}, **dates(rng))
    if form == 'personal':
        body = rng.choice([REST, HOURS])
        rows = [{'person_id': person, 'amount': body['hours'], **({'assignment_type_ids': [WARD]} if rng.random() < .3 else {}), **dates(rng)}
                for person in rng.sample(PEOPLE, 2)]
        return policy({'rule': body, 'per_person': rows, 'listed_only': rng.random() < .5}, **dates(rng))
    entry, key = rng.choice([('hours_per_period', 'max'), ('hours_per_period', 'max'), ('rest_between_duties', 'min')])
    lines = []
    for tree in rng.sample(WHO[1:], rng.randint(1, 3)):
        value, level = (11, 'mandatory') if key == 'min' else rng.choice(
            [(1, 'mandatory'), (1, 'mandatory'), (1, 'mandatory'), (None, 'mandatory'), (1, 'high'), (1, None)])
        lines.append(line(numbers={key: {'value': value, 'level': level}}, **({'who': tree} if tree else {}),
                          **({'where': rng.choice(WHERE)} if rng.random() < .3 else {}), **dates(rng)))
    return {**rule(entry, *lines, settings={'max_hours': {'window': 'day'}} if key == 'max' else {}), 'starts_on': '2020-01-01',
            **dates(rng)}


def replaced(rng):
    """A limit, and the narrower one of the same kind that takes its place for the people and duties it matches."""
    broad = policy({'rule': HOURS}, **dates(rng))
    trees = [tree for tree in (rng.choice(WHO[2:]), rng.choice([None, *WHERE])) if tree]
    return [broad, policy({'rule': {**HOURS, 'include_overtime': rng.random() < .7}, 'overrides': [broad['id']],
                           'scope': {'conditions': {'match': 'all', 'conditions': trees}}}, **dates(rng))]


def rules(rng):
    return [generated(rng) for _ in range(rng.randint(1, 4))] + (replaced(rng) if rng.random() < .3 else [])


@pytest.mark.parametrize('seed', range(20))
def test_nobody_is_said_to_be_limited_where_the_check_says_nothing(seed):
    data = world(rules(random.Random(seed)))
    real, words = judged(data), said(data)
    # "May miss" is the careful answer where only the duty decides; the other two are promises.
    assert {p: real[p] for p in PEOPLE if words[p] != 'partly'} == {p: words[p] for p in PEOPLE if words[p] != 'partly'}


def ranked(rank, **row):
    return policy({'rule': REST, 'scope': {'category_ids': [rank]}}, **row)


def hours_lines(*rows):
    return {**rule('hours_per_period', *(line(numbers={'max': {'value': fields.pop('value', 1), 'level': level}}, **fields)
                                       for level, fields in rows),
                   settings={'max_hours': {'window': 'day'}}), 'starts_on': '2020-01-01'}


def takes_over(narrower):
    broad = policy({'rule': HOURS})
    return [broad, policy({'rule': narrower, 'overrides': [broad['id']], 'scope': {'conditions': who('category_ids', SENIOR)}})]


NO_OVERTIME = {**HOURS, 'include_overtime': False}
ALL, NONE, SOME = {p: 'covered' for p in PEOPLE}, {p: 'without' for p in PEOPLE}, {p: 'partly' for p in PEOPLE}
CASES = {
    'one rank only': (lambda: [ranked(SENIOR)], {**ALL, JUN: 'without', JOINS: 'without', CHANGES: 'partly'}),
    'one rule for each rank': (lambda: [ranked(SENIOR), ranked(JUNIOR)], ALL),
    'from a later year': (lambda: [policy({'rule': REST}, starts_on='2030-01-01')], NONE),
    'two periods with days between': (lambda: [policy({'rule': REST}, ends_on=str(DAYS[1])),
                                               policy({'rule': REST}, starts_on=str(DAYS[4]))], SOME),
    'two periods without a gap': (lambda: [policy({'rule': REST}, ends_on=str(DAYS[3])),
                                           policy({'rule': HOURS}, starts_on=str(DAYS[3]))], ALL),
    'overtime left out': (lambda: [policy({'rule': NO_OVERTIME})], SOME),
    'replaced by one that leaves overtime out': (lambda: takes_over(NO_OVERTIME),
                                                 {**SOME, JUN: 'covered', JOINS: 'covered'}),
    'replaced by one as good': (lambda: takes_over(HOURS), ALL),
    'only at one clinic': (lambda: [policy({'rule': REST, 'scope': {'service_ids': [NORTH]}})], SOME),
    'its own number at one clinic': (lambda: [hours_lines(('mandatory', {}), ('mandatory', {'where': who('service_ids', NORTH)}))], ALL),
    'advice at one clinic beside it': (lambda: [hours_lines(('mandatory', {}), ('high', {'where': who('service_ids', NORTH)}))], ALL),
    'no limit for one rank': (lambda: [hours_lines(('mandatory', {}), ('mandatory', {'who': who('category_ids', SENIOR), 'value': None}))],
                              {**NONE, JUN: 'covered', JOINS: 'covered', CHANGES: 'partly'}),
    'strength taken from a line for one clinic': (lambda: [hours_lines(
        ('high', {}), ('mandatory', {'where': who('service_ids', NORTH)}), (None, {'who': who('category_ids', SENIOR, JUNIOR)}))], SOME),
    'strength taken from a line for every other clinic': (lambda: [hours_lines(
        ('high', {}), ('mandatory', {'where': who('service_ids', NORTH, op='none')}), (None, {'who': who('category_ids', SENIOR, JUNIOR)}))], SOME),
    'one duty type and then the other': (lambda: [policy({'rule': REST, 'scope': {'assignment_type_id': t}}) for t in (WARD, NIGHT)], ALL),
    'one duty type': (lambda: [policy({'rule': REST, 'scope': {'assignment_type_id': WARD}})], SOME),
    'advice': (lambda: [policy({'rule': HOURS, 'severity': 'advisory'})], NONE),
}


@pytest.mark.parametrize('case', CASES)
def test_who_a_limit_holds_for_and_when(case):
    make, expected = CASES[case]
    data = world(make())
    assert said(data) == expected
    assert judged(data) == expected


# ---- Work that goes on: every day of a month, without a break in it ----

MONTH = [FIRST + timedelta(days=n) for n in range(30)]
STRETCHES = [MONTH[0:10], MONTH[10:20], MONTH[20:30]]  # what begins or ends in these tests does so where one ends
WORKERS = [SEN, JUN, CHANGES, TAGGED, SKILLED]
TOO_MUCH = {'QUOTA_ABOVE_MAXIMUM', 'MIN_REST', 'MAX_HOURS', 'CONSECUTIVE_DAYS', 'CONSECUTIVE_DUTY_DAYS', 'REST_AFTER_DUTY_RUN'}
# What somebody works in the morning and in the afternoon of the nth day: always the same, or from one to the other.
WAYS = {
    'ward': lambda n: [(WARD, []), (WARD, [])], 'night': lambda n: [(NIGHT, []), (NIGHT, [])],
    'types by day': lambda n: [((WARD, NIGHT)[n % 2], [])] * 2, 'types within a day': lambda n: [(WARD, []), (NIGHT, [])],
    'clinics by day': lambda n: [(WARD, [(NORTH, SOUTH)[n % 2]])] * 2, 'one clinic': lambda n: [(NIGHT, [NORTH])] * 2,
}


def month(policies, exceptions=()):
    data = world(policies)
    return {**data, 'workspace': {**data['workspace'], 'ends_on': str(FIRST + timedelta(days=30))}, 'exceptions': list(exceptions),
            'quota_context': {'complete': True, 'start': '2026-09-01T00:00:00+02:00', 'end': '2027-01-01T00:00:00+02:00', 'publications': []},
            'people': {p: {**data['people'][p], 'display_name': p} for p in WORKERS},
            'memberships': [*(member(p, SENIOR) for p in (SEN, TAGGED, SKILLED)), member(JUN, JUNIOR),
                            member(CHANGES, JUNIOR, last=str(MONTH[10])), member(CHANGES, SENIOR, str(MONTH[10]))]}


def exception(rule, person, first=0, last=30, **row):
    return {'id': str(uuid.uuid4()), 'policy_id': rule['id'], 'policy_revision': 1, 'person_id': person, 'status': 'approved',
            'starts_on': str(FIRST + timedelta(days=first)), 'ends_on': str(FIRST + timedelta(days=last)), **row}


def worked(data, days, way):
    """Everybody works 04:00–11:30 and 12:00–14:00 on each of these days."""
    shifts = []
    for person in WORKERS:
        for n, day in enumerate(days):
            for (typ, clinics), (a, b) in zip(WAYS[way](n), (('04:00', '11:30'), ('12:00', '14:00'))):
                start, end, ident = f'{day}T{a}:00+02:00', f'{day}T{b}:00+02:00', f'{person}/{day}/{a}'
                shifts.append({'id': ident, 'workspace_id': 'w', 'assignment_type_id': typ, 'location_id': 'place', 'start': start,
                    'end': end, 'service_ids': clinics, 'attributes': {}, 'locked': False, 'cancelled': False, 'revision': 1,
                    'type_revision': 1, 'type_snapshot': data['types'][typ],
                    'participants': [{'id': 'a' + ident, 'person_id': person, 'participation': 'staff', 'start': start, 'end': end,
                                      'supervisor_person_id': None, 'overtime': False, 'override_reason': ''}]})
    return {**data, 'shifts': shifts, 'focus_ids': [shift['id'] for shift in shifts]}


def judged_at_work(data):
    """Whether the check stops each person somewhere in each stretch, however they work it."""
    stopped = {p: [] for p in WORKERS}
    for days in STRETCHES:
        for way in WAYS:
            hit = {f['person_id'] for f in evaluate(worked(data, days, way))['findings'] if f['code'] in TOO_MUCH and f['severity'] == 'error'}
            for person in WORKERS:
                stopped[person].append(person in hit)
    return {p: 'covered' if all(got) else 'partly' if any(got) else 'without' for p, got in stopped.items()}


def said_at_work(data):
    limits, states = WorkLimits({**data, 'policies': active_rules(data['policies'], context=data)}, 'd', FIRST, FIRST + timedelta(days=30)), {}
    for person in WORKERS:
        got = limits.read(data, people=[person])
        states[person] = 'without' if not got['mandatory'] or got['without'] else 'partly' if got['partly'] else 'covered'
    return states


def monthly(rng):
    """Rules that people meet only when they go on working, and exceptions from them."""
    policies, exceptions = [], []
    for _ in range(rng.randint(1, 4)):
        some = rng.choice([[WARD], [NIGHT], [WARD, NIGHT]])
        rule = rng.choice([HOURS, HOURS, {'kind': 'max_hours', 'hours': 5, 'window': 'week'},
                           {'kind': 'max_hours', 'hours': 24, 'window': 'day'}, {'kind': 'max_consecutive_days', 'maximum': 3},
                           {'kind': 'max_consecutive_days', 'maximum': 3}, REST,
                           {'kind': 'max_consecutive_duty_days', 'maximum': 3, 'assignment_type_ids': some},
                           {'kind': 'max_consecutive_duty_days', 'maximum': 3, 'assignment_type_ids': some},
                           {'kind': 'rest_after_duty_run', 'run_days': 2, 'hours': 20, 'assignment_type_ids': some}])
        trees = [tree for tree in (rng.choice(WHO[:8] + [None] * 4), rng.choice([None, None, None, *WHERE])) if tree]
        waivable = rule['kind'] in ('max_hours', 'max_consecutive_days')
        a, b = sorted(rng.sample((0, 10, 20, 30), 2))
        made = policy({'rule': rule, 'scope': {'conditions': {'match': 'all', 'conditions': trees}} if trees else {}, 'exception_allowed': waivable},
                      **({'starts_on': str(FIRST + timedelta(days=a)), 'ends_on': str(FIRST + timedelta(days=b))} if rng.random() < .3 else {}))
        policies.append(made)
        for person in rng.sample(WORKERS, 2) if waivable else ():
            a, b = sorted(rng.sample((-10, 0, 10, 20, 30, 40), 2))
            exceptions.append(exception(made, person, a, b, **rng.choice([{}, {}, {}, {}, {'status': 'proposed'}, {'policy_revision': 2}])))
    return policies, exceptions


def untold(real, words):
    """The people told something the check does not bear out. "May miss" is the careful answer and promises nothing."""
    return {p: (words[p], real[p]) for p in real if words[p] != 'partly' and words[p] != real[p]}


@pytest.mark.parametrize('seed', range(12))
def test_nobody_is_said_to_be_limited_who_can_work_on_without_one(seed):
    data = month(*monthly(random.Random(seed)))
    assert not untold(judged_at_work(data), said_at_work(data))


DAYS_IN_A_ROW, LONG_DAY = {'kind': 'max_consecutive_days', 'maximum': 3}, {'kind': 'max_hours', 'hours': 1, 'window': 'day'}


def waived(rule, *spans, **row):
    made = policy({'rule': rule, 'exception_allowed': True})
    return [made], [exception(made, JUN, *span, **row) for span in spans]


def by_type(rule, listed=False):
    return [policy({'rule': {**rule, 'assignment_type_ids': [t]}} if listed else {'rule': rule, 'scope': {'assignment_type_id': t}})
            for t in (WARD, NIGHT)]


EVERY, NOBODY, SOMETIMES = ({p: state for p in WORKERS} for state in ('covered', 'without', 'partly'))
AT_WORK = {  # what is said, and what the check does where the careful answer differs
    'an exception for a time': (lambda: waived(LONG_DAY, (0, 10)), {**EVERY, JUN: 'partly'}, None),
    'an exception for all the time': (lambda: waived(LONG_DAY, (-10, 40)), {**EVERY, JUN: 'without'}, None),
    'exceptions one after the other': (lambda: waived(LONG_DAY, (0, 10), (10, 40)), {**EVERY, JUN: 'without'}, None),
    'an exception from days in a row': (lambda: waived(DAYS_IN_A_ROW, (-10, 40)), {**EVERY, JUN: 'partly'}, {**EVERY, JUN: 'without'}),
    'an exception nobody approved': (lambda: waived(LONG_DAY, (0, 40), status='proposed'), EVERY, None),
    'an exception from an earlier revision': (lambda: waived(LONG_DAY, (0, 40), policy_revision=2), EVERY, None),
    'hours off after a run': (lambda: ([policy({'rule': {'kind': 'rest_after_duty_run', 'run_days': 2, 'hours': 20,
                                                         'assignment_type_ids': [WARD, NIGHT]}})], []), SOMETIMES, NOBODY),
    'days in a row of each type': (lambda: (by_type({'kind': 'max_consecutive_duty_days', 'maximum': 3}, listed=True), []), SOMETIMES, None),
    'days in a row of every type': (lambda: ([policy({'rule': {'kind': 'max_consecutive_duty_days', 'maximum': 3,
                                                               'assignment_type_ids': [NIGHT, WARD]}})], []), EVERY, None),
    'days in a row in each type': (lambda: (by_type(DAYS_IN_A_ROW), []), SOMETIMES, None),
    'half a day of each type': (lambda: (by_type({'kind': 'max_hours', 'hours': 12, 'window': 'day'}), []), SOMETIMES, NOBODY),
    'few hours of each type': (lambda: (by_type(LONG_DAY), []), EVERY, None),
    'all the hours there are': (lambda: ([policy({'rule': {'kind': 'max_hours', 'hours': 24, 'window': 'day'}}),
                                          policy({'rule': {'kind': 'max_hours', 'hours': 168, 'window': 'week'}})], []), NOBODY, None),
}


@pytest.mark.parametrize('case', AT_WORK)
def test_who_is_limited_when_the_work_goes_on(case):
    make, words, real = AT_WORK[case]
    data = month(*make())
    assert said_at_work(data) == words
    assert judged_at_work(data) == (real or words)


def quota(amount, **period):
    return policy({'rule': {'kind': 'block_quota', 'metric': 'scheduled_hours', 'comparison': 'maximum', 'amount': amount, 'starts_on': '2026-10-01',
                            **period}})


REPEATS = {'week': {'window_alignment': 'calendar_week'}, 'month': {'window_alignment': 'calendar_month'}, 'any days': {'window_days': 7},
           'blocks': {'window_alignment': 'fixed', 'window_days': 7}}


@pytest.mark.parametrize('period', [*({'repeat': True, **window} for window in REPEATS.values()), {'ends_on': '2026-11-10'}], ids=[*REPEATS, 'one block'])
def test_hours_in_a_period_are_a_limit_with_or_without_an_end(period):
    data = month([quota(40, **period)])
    assert judged_at_work(data) == said_at_work(data) == EVERY


def from_the_28th(rule, last='2026-11-01', **row):
    """A rota from 28 October, everybody at work 38 hours in its four days: (said, whether the check stops somebody)."""
    made = rule if isinstance(rule, dict) and 'definition' in rule else policy({'rule': rule}, **row)
    days = [date(2026, 10, day) for day in (28, 29, 30, 31)]
    data = {**month([made]), 'workspace': {**month([])['workspace'], 'starts_on': '2026-10-28', 'ends_on': '2026-11-01'}}
    limits = WorkLimits({**data, 'policies': active_rules(data['policies'], context=data)}, 'd', days[0], last)
    got = limits.read(data, people=[SEN])
    codes = {f['code'] for way in WAYS for f in evaluate(worked(data, days, way))['findings'] if f['severity'] == 'error' and f['person_id'] == SEN}
    return ('without' if not got['mandatory'] or got['without'] else 'partly' if got['partly'] else 'covered'), bool(codes & TOO_MUCH)


def test_the_part_of_a_period_a_quota_cuts_off_is_measured_by_its_own_length():
    """In force from 28 October, a month's hours count only four days of October: 160 hours do not fit into them."""
    monthly = {'repeat': True, 'window_alignment': 'calendar_month', 'starts_on': '2026-10-28'}
    assert from_the_28th(quota(160, **monthly)) == ('partly', False)
    assert from_the_28th(quota(30, **monthly)) == ('covered', True)
    # From November on the months are whole; until then it may miss.
    assert from_the_28th(quota(160, **monthly), '2027-01-01')[0] == 'partly'
    whole = month([quota(160, **monthly)])
    later = WorkLimits({**whole, 'policies': active_rules(whole['policies'], context=whole)}, 'd', date(2026, 11, 1))
    assert not later.needs_people and later.result()['mandatory']
    # Days of duty types in a row before the rule began do not count either: four days never pass a number of four.
    run = {'kind': 'max_consecutive_duty_days', 'maximum': 4, 'assignment_type_ids': [WARD, NIGHT]}
    assert from_the_28th(run, starts_on='2026-10-28', ends_on='2026-11-01') == ('partly', False)


def of_a_rank_until(changes, rules, first, last):
    """JUN changes rank on a day while everybody goes on working from `first` to `last`; SEN keeps their rank. For both:
    what is said, and the days on which the check stops them."""
    days = [first + timedelta(days=n) for n in range((last - first).days)]
    data = {**month(rules), 'workspace': {**month([])['workspace'], 'starts_on': str(first), 'ends_on': str(last)},
            'memberships': [member(SEN, SENIOR), member(JUN, JUNIOR, last=str(changes)), member(JUN, SENIOR, str(changes))]}
    limits = WorkLimits({**data, 'policies': active_rules(data['policies'], context=data)}, 'd', first, last)
    findings = [f for way in ('ward', 'types by day') for f in evaluate(worked(data, days, way))['findings']
                if f['severity'] == 'error' and f['code'] in TOO_MUCH]
    def told(person):
        got = limits.read(data, people=[person])
        return 'without' if got['without'] else 'partly' if got['partly'] else 'covered'
    return {person: (told(person), any(f['person_id'] == person for f in findings)) for person in (SEN, JUN)}


def for_each_rank(rule):
    return [policy({'rule': rule, 'scope': {'category_ids': [rank]}}) for rank in (SENIOR, JUNIOR)]


END_OF_OCTOBER = date(2026, 10, 28), date(2026, 11, 1)  # 38 hours at work in four days


@pytest.mark.parametrize('rule, says, stops', [
    # A month's hours of the new rank count four days of October only: 160 do not fit in, 30 do.
    ({'amount': 160, 'window_alignment': 'calendar_month'}, 'partly', False),
    ({'amount': 30, 'window_alignment': 'calendar_month'}, 'covered', True),
    # The 28th is a Wednesday and the week begins on Monday: five days are left of it, 120 hours.
    ({'amount': 130, 'window_alignment': 'calendar_week'}, 'partly', False),
    ({'amount': 30, 'window_alignment': 'calendar_week'}, 'covered', True),
])
def test_a_change_of_rank_leaves_the_new_ranks_period_only_its_own_days(rule, says, stops):
    rules = for_each_rank({'kind': 'block_quota', 'metric': 'scheduled_hours', 'comparison': 'maximum', 'starts_on': '2026-10-01', 'repeat': True, **rule})
    got = of_a_rank_until(END_OF_OCTOBER[0], rules, *END_OF_OCTOBER)
    assert got[JUN] == (says, stops) and got[SEN][0] == 'covered'  # who keeps their rank has the whole period


@pytest.mark.parametrize('rule, changes, first, last', [
    # 9.5 hours a day. The month, 160 for each rank: 123.5 hours before the 28th and 38 from it on, 161.5 together.
    ({'amount': 160, 'window_alignment': 'calendar_month'}, date(2026, 10, 28), date(2026, 10, 15), date(2026, 11, 1)),
    # The week, 60 for each rank: 47.5 hours before the Saturday and 19 from it on, 66.5 together.
    ({'amount': 60, 'window_alignment': 'calendar_week'}, date(2026, 10, 10), date(2026, 10, 5), date(2026, 10, 12)),
])
def test_the_count_follows_the_check_where_a_rank_changes_inside_the_period(rule, changes, first, last):
    """The check counts the hours of each rank apart (#5044 makes it count all of them against both numbers). When this
    turns red the check has learnt it: a period with a change of rank inside then stops the person, and `_within` and
    `lasts` in packages/domain/work_limits.py must no longer cut the period at the change."""
    rules = for_each_rank({'kind': 'block_quota', 'metric': 'scheduled_hours', 'comparison': 'maximum', 'starts_on': '2026-10-01', 'repeat': True, **rule})
    got = of_a_rank_until(changes, rules, first, last)
    assert got[SEN] == ('covered', True)  # the same work, one rank throughout: too much
    assert got[JUN] == ('partly', False), 'the check now counts the whole period: the count of people must do so too'


def test_a_short_time_in_a_rank_is_too_short_for_its_days_in_a_row_and_its_week():
    first, last = date(2026, 10, 5), date(2026, 10, 17)
    in_a_row, week = for_each_rank({'kind': 'max_consecutive_days', 'maximum': 4}), for_each_rank({'kind': 'max_hours', 'hours': 60, 'window': 'week'})
    assert of_a_rank_until(date(2026, 10, 11), in_a_row, first, last) == {SEN: ('covered', True), JUN: ('covered', True)}
    # Four days before the change and any number after it: the first four pass no number of four.
    data = {**month(in_a_row), 'memberships': [member(JUN, SENIOR, last='2026-10-05'), member(JUN, JUNIOR, '2026-10-05', '2026-10-09'), member(JUN, SENIOR, '2026-10-09')]}
    limits = WorkLimits({**data, 'policies': active_rules(data['policies'], context=data)}, 'd', first, last)
    assert limits.read(data, people=[JUN])['partly'] == 1
    assert of_a_rank_until(date(2026, 10, 10), week, first, last)[JUN][0] == 'partly'  # Saturday and Sunday hold 48 hours
    assert of_a_rank_until(date(2026, 10, 9), week, first, last)[JUN][0] == 'covered'


def test_a_count_that_fails_stops_nothing_and_says_so(caplog, monkeypatch):
    from packages.domain.solver_control import Cancelled, StopGraceExpired
    data = {**worked(month([policy({'rule': REST})]), MONTH[:1], 'ward')}
    assert rota_work_limits(data)['mandatory']
    with caplog.at_level(logging.ERROR):
        assert rota_work_limits({**data, 'policies': [{'broken': True}], '_active_policies': [{'broken': True}]}) is None
    assert 'work_limits_not_counted' in caplog.text
    for stop in (Cancelled, StopGraceExpired):  # a person's Stop and the time limit still end the run
        monkeypatch.setattr(WorkLimits, 'read', lambda *_, stop=stop, **__: (_ for _ in ()).throw(stop()))
        with pytest.raises(stop):
            rota_work_limits(data)


def test_a_clinics_own_number_leaves_the_general_one_in_place_unless_its_rule_replaces_it():
    """A line for one clinic comes beside the general line, which goes on counting every clinic. A rule that replaces
    the general one there leaves each with its own days: a day here and a day there never reach either number."""
    lines = {**rule('days_in_a_row', line(numbers={'max': {'value': 3, 'level': 'mandatory'}}),
                    line(numbers={'max': {'value': 3, 'level': 'mandatory'}}, where=who('service_ids', NORTH))), 'starts_on': '2020-01-01'}
    beside = month([lines])
    assert judged_at_work(beside) == said_at_work(beside) == EVERY
    general = policy({'rule': DAYS_IN_A_ROW})
    instead = month([general, policy({'rule': DAYS_IN_A_ROW, 'overrides': [general['id']], 'scope': {'conditions': who('service_ids', NORTH)}})])
    assert judged_at_work(instead) == said_at_work(instead) == SOMETIMES


def test_a_draft_is_counted_by_the_dates_its_safety_rules_read_today():
    """A cohort that begins later than when the draft was made: the rest rule for everybody outside it reads the new date."""
    cohort = '00000000-0000-4000-8000-000000000031'
    outside = policy({'rule': REST, 'scope': {'conditions': who('cohort_ids', cohort, op='none')}})
    outside['definition']['scope']['_current_safety_scope'] = True
    dates = {'active': True, 'programme_id': None, 'ends_on': None}
    rotation = {'id': 'r', 'person_id': JUN, 'department_id': 'd', 'cohort_id': cohort, 'rotation_type_id': None, 'starts_on': '2020-01-01', 'ends_on': None}
    data = {**world([outside]), 'cohorts': {cohort: {**dates, 'starts_on': str(DAYS[3])}}, 'rotations': [rotation]}
    assert said(data)[JUN] == judged(data)[JUN] == 'partly'
    made_before = {**data, 'cohorts': {cohort: {**dates, 'starts_on': '2020-01-01'}}, '_current_safety_scope_inputs': {'cohorts': data['cohorts']}}
    assert said(made_before)[JUN] == judged(made_before)[JUN] == 'partly'
    assert said(made_before)[SEN] == judged(made_before)[SEN] == 'covered'


def test_a_run_of_duty_types_limits_only_those_types():
    run = {'kind': 'max_consecutive_duty_days', 'maximum': 1}
    nights = world([policy({'rule': {**run, 'assignment_type_ids': [NIGHT]}})])
    assert set(said(nights).values()) == {'partly'}
    assert set(said(world([policy({'rule': {**run, 'assignment_type_ids': [NIGHT, WARD]}})])).values()) == {'covered'}
    codes = [{f['person_id'] for f in evaluate(busy(nights, typ, []))['findings'] if f['code'] == 'CONSECUTIVE_DUTY_DAYS'}
             for typ in (NIGHT, WARD)]
    assert codes == [set(PEOPLE), set()]


def test_a_rota_counts_its_own_people_duty_types_and_days():
    def counts(limits, *people, typ=WARD):
        duties = busy(world(limits), typ, [])
        shifts = [shift for shift in duties['shifts'] if shift['participants'][0]['person_id'] in people]
        focus = [shift['id'] for shift in shifts]
        return rota_work_limits({**duties, 'focus_ids': focus})
    reach = {'mandatory': True, 'advised': False, 'people': 2, 'without': 0, 'partly': 0}
    seniors = [ranked(SENIOR)]
    assert counts(seniors, SEN, TAGGED) == reach  # Others in the department are not in this rota.
    assert counts(seniors, SEN, JUN) == {**reach, 'without': 1}
    assert counts(seniors, SEN, CHANGES) == {**reach, 'partly': 1}
    wards = [policy({'rule': REST, 'scope': {'assignment_type_id': WARD}})]
    assert counts(wards, SEN, JUN) == reach and counts(wards, SEN, JUN, typ=NIGHT) == {**reach, 'without': 2}
    # A limit that ends before the rota does, and one that only begins after it.
    assert counts([ranked(SENIOR, ends_on=str(DAYS[2]))], SEN, TAGGED) == {**reach, 'partly': 2}
    assert counts([ranked(SENIOR, starts_on=LAST)], SEN, TAGGED) == {**reach, 'mandatory': False, 'people': 0}
    assert counts([policy({'rule': HOURS, 'severity': 'advisory'})], SEN) == {
        **reach, 'mandatory': False, 'advised': True, 'people': 0}


def test_all_people_are_read_against_the_rules_once(monkeypatch):
    """150 people and 100 rules, a rank each: every rule is asked about a person at most once for each of their spans."""
    data = world([])
    ranks = [f'00000000-0000-4000-8000-0000000002{n:02}' for n in range(10)]
    people = [f'00000000-0000-4000-8000-000000001{n:03}' for n in range(150)]
    data |= {'categories': {rank: {'active': True} for rank in ranks}, 'people': {p: {'active': True, 'tags': []} for p in people},
             'memberships': [member(p, ranks[n % 10]) for n, p in enumerate(people)]}
    data['policies'] = active_rules([ranked(ranks[n % 10], starts_on=f'20{20 + n // 10}-01-01') for n in range(100)], context=data)
    limits, asked = WorkLimits(data, 'd', date(2020, 1, 1)), []
    original = WorkLimits._holds
    monkeypatch.setattr(WorkLimits, '_holds', lambda self, *args: asked.append(args[1]) or original(self, *args))
    assert limits.read(data) == {'mandatory': True, 'advised': False, 'people': 150, 'without': 0, 'partly': 0}
    assert len(asked) <= 150 * 100 * 10
    asked.clear()
    everyone = WorkLimits({**data, 'policies': [*data['policies'], policy({'rule': REST})]}, 'd', FIRST)
    assert not everyone.needs_people and everyone.read(data)['mandatory'] and not asked, 'one limit for everybody answers alone'
