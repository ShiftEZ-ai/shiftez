"""A maximum of hours or duties over a rolling period counts the same with or without a minimum or a target beside it
(issue 4633): any N x 24 real hours, and all of a person's work. The minimum and the target keep their calendar days.

One day is the exception. "Per day" beside a minimum was always stored like a rolling period of one day and counted from
midnight to midnight, so nobody can tell which was meant: it keeps the calendar day, now with all of a person's work.

The judge below reads the duties by hand and uses nothing of the engine."""
import copy
import csv
import io
from datetime import date, timedelta
from random import Random
from zoneinfo import ZoneInfo

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain import quotas
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as greedy
from packages.domain.quotas import quota_csv, shown_rows
from packages.domain.rule_groups import canonical_model, plan
from packages.domain.rule_explainer import explain_rules
from packages.domain.rule_lines import attention
from packages.domain.score import schedule_score
from packages.domain.time import aware
from packages.domain.validation import evaluate
from tests.rota_strategies import CLINIC, DEPARTMENT, RANK, instant, snapshot, uid, with_places

pytestmark = pytest.mark.unit

ZONE, WINTER, AUTUMN, SPRING = 'Europe/London', '2027-01-11', '2026-10-22', '2027-03-25'  # the clocks change on the third night of the last two
ANY_24, CALENDAR = 'any 24 hours', 'calendar day'


def limit(hours, window, version=2):
    period = {'kind': 'rolling', 'days': 1} if window == ANY_24 else {'kind': 'day'}
    counted = {'measure': 'scheduled_hours', 'period': period} if version == 2 else {
        'settings': {'max_hours': {'window': 'rolling', 'window_days': 1} if window == ANY_24 else {'window': 'day'}}}
    line = {'id': uid('line'), 'numbers': {'max': {'value': hours, 'level': 'mandatory'}}, **counted}
    definition = PolicyDefinition.model_validate({'rule': {'kind': 'catalogue', 'id': 'workload_limit' if version == 2 else 'hours_per_period',
                                                           'catalogue_version': version, 'lines': [line]}}).model_dump(mode='json')
    return {'id': uid('limit'), 'name': 'Hours', 'kind': 'catalogue', 'department_id': DEPARTMENT, 'status': 'active', 'active': True,
            'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': definition}


def rota(first, *duties, placed=True):
    """One person; each duty (day, start, end), an end at or before its start on the next day."""
    data = snapshot({'zone': ZONE, 'first': first, 'people': 1, 'duties': [[0, 'day'] for _ in duties], 'rules': [], 'leave': [],
                     'cover': {'day': [0, None]}, 'placed': []})
    for shift, (day, start, end) in zip(data['shifts'], duties):
        on = date.fromisoformat(first) + timedelta(days=day)
        shift['start'], shift['end'] = instant(on, start, ZONE).isoformat(), instant(on + timedelta(days=int(end <= start)), end, ZONE).isoformat()
    if not placed:  # every duty wants a person, so that only the limit keeps a scheduler from filling it
        for definition in (*(row['definition'] for row in data['types'].values()), *(shift['type_snapshot']['definition'] for shift in data['shifts'])):
            definition['requirements'][0]['target'] = 1
    return with_places(data, {(uid(f'd{n}'), uid('p0')) for n in range(len(duties))}) if placed else data


def duty_spans(data):
    return [(aware(shift['start']), aware(shift['end'])) for shift in data['shifts'] if shift['participants']]


def scheduled(engine, data, policy):
    """The rota a scheduler fills, and how many places it filled."""
    result = engine({**copy.deepcopy(data), 'policies': [policy]}, 5, deterministic=True)
    assert result['validation']['valid'], result['status']
    filled = copy.deepcopy(data)
    for shift in filled['shifts']:
        shift['participants'] += [row['participant'] for row in result['additions'] if row['shift_id'] == shift['id']]
    return filled, len(result['additions'])


ENGINES = pytest.mark.parametrize('engine', [cp_sat, greedy], ids=['cp_sat', 'greedy'])
BESIDE = pytest.mark.parametrize('beside', [{}, {'min': 0}, {'target': 1}], ids=['alone', 'a minimum', 'a target'])
VERSIONS = pytest.mark.parametrize('version', [1, 2])
MEASURES = pytest.mark.parametrize('measure', ['scheduled_hours', 'duties'])


def most(data, measure, days, extra=()):
    """The judge: the most hours, or duties begun, in any N x 24 real hours."""
    spans, wide = [*duty_spans(data), *extra], timedelta(hours=24 * days)
    if measure == 'duties':
        return max((sum(at <= a < at + wide for a, _ in spans) for at, _ in spans), default=0)
    starts = [a for a, _ in spans] + [b - wide for _, b in spans]
    return max((sum((max(timedelta(0), min(b, at + wide) - max(a, at)) for a, b in spans), timedelta(0)) for at in starts), default=timedelta(0)) / timedelta(hours=1)


def maximum(value, days=1, beside=None, measure='scheduled_hours', version=2, first=WINTER, **quota):
    """One line with this maximum, alone or beside a minimum or a target. A quota needs counting dates, a limit has none."""
    numbers = {**(beside or {}), 'max': value}
    dates = {'starts_on': str(date.fromisoformat(first) - timedelta(days=60)), 'ends_on': str(date.fromisoformat(first) + timedelta(days=120))} if beside or quota else {}
    if version == 2:
        counted = {'measure': measure, 'period': {'kind': 'rolling', 'days': days, **dates}, **({'settings': {'block_quota': quota}} if quota else {})}
    elif dates:
        counted = {'settings': {'block_quota': {'metric': measure, 'window_alignment': 'rolling', 'window_days': days, **dates, **quota}}}
    else:
        kind = 'max_hours' if measure == 'scheduled_hours' else 'max_duties'
        counted = {'settings': {kind: {'window': 'rolling', 'window_days': days}}}
    entry = 'workload_limit' if version == 2 else 'hours_per_period' if measure == 'scheduled_hours' else 'duties_per_period'
    line = {'id': uid('line'), 'numbers': {key: {'value': number, 'level': 'medium' if key == 'target' else 'mandatory'} for key, number in numbers.items()}, **counted}
    return {**limit(8, ANY_24), 'definition': PolicyDefinition.model_validate({'rule': {'kind': 'catalogue', 'id': entry, 'catalogue_version': version, 'lines': [line]}}).model_dump(mode='json')}


def known(data, first=WINTER):
    start = date.fromisoformat(first)
    data['workspace']['ends_on'] = str(start + timedelta(days=30))
    data['quota_context'] = {'start': instant(start - timedelta(days=70), '00:00', ZONE).isoformat(), 'end': instant(start + timedelta(days=130), '00:00', ZONE).isoformat(), 'complete': True}
    return data


def over(data, policy):
    """The amounts the check says are above the maximum."""
    return {round(x['detail']['actual'], 3) for x in evaluate({**copy.deepcopy(data), 'policies': [policy]})['findings']
            if x['rule_id'] == policy['id'] and x['severity'] == 'error' and 'actual' in (x['detail'] or {})}


def ends(first, last, days):
    """Work on the first day and on the last, `days` later."""
    return known(rota(WINTER, (3, *first), (3 + days, *last)))


@VERSIONS
@pytest.mark.parametrize('other', [{'min': 0}, {'target': 1}], ids=['a minimum', 'a target'])
def test_one_day_beside_another_number_keeps_the_calendar_day(version, other):
    night = known(rota(WINTER, (0, '20:00', '08:00')))
    assert over(night, maximum(8, 1, other, version=version)) == set() and over(night, maximum(7, 1, other, version=version)) == {8}
    assert over(night, maximum(8, 1, version=version)) == {12}  # alone it was always any 24 hours


@pytest.mark.parametrize('beside', [{'min': 0}, {'target': 1}], ids=['a minimum', 'a target'])
def test_a_calendar_week_beside_another_number_counts_work_elsewhere(beside):
    """The common line. The week stays the same week; 40 hours here and 10 elsewhere are 50."""
    data = known(rota(WINTER, *((day, '08:00', '16:00') for day in range(5))))
    away = [(instant(date.fromisoformat(WINTER) + timedelta(days=5), '08:00', ZONE), instant(date.fromisoformat(WINTER) + timedelta(days=5), '18:00', ZONE))]
    policy = maximum(48, 7, beside)
    line = policy['definition']['rule']['lines'][0]
    line['settings']['block_quota'].update(window_alignment='calendar_week', window_days=None)
    assert over(data, policy) == set()
    data['availability'] = [{'id': uid('elsewhere'), 'person_id': uid('p0'), 'kind': 'external_commitment', 'start': a.isoformat(), 'end': b.isoformat()} for a, b in away]
    assert over(data, policy) == {50}


@BESIDE
@pytest.mark.parametrize('days', [2, 7, 14])
@pytest.mark.parametrize('first,last,hours', [(('14:00', '22:00'), ('06:00', '14:00'), 16), (('12:00', '00:00'), ('00:00', '12:00'), 24)], ids=['late then early', 'noon to noon'])
def test_work_at_both_ends_of_the_period_counts_together(beside, days, first, last, hours):
    """Calendar days never see both in one period: up to 12 hours went missing."""
    data = ends(first, last, days)
    assert most(data, 'scheduled_hours', days) == hours
    assert over(data, maximum(hours - 1, days, beside)) == {hours}
    assert over(data, maximum(hours, days, beside)) == set()


@BESIDE
def test_duties_count_in_the_period_in_which_they_start(beside):
    data = ends(('20:00', '23:00'), ('01:00', '04:00'), 2)
    assert over(data, maximum(1, 2, beside, 'duties')) == {2}
    apart = ends(('01:00', '04:00'), ('02:00', '05:00'), 2)  # 49 hours from start to start
    assert over(apart, maximum(1, 2, beside, 'duties')) == set()


@BESIDE
@pytest.mark.parametrize('first,hours', [(AUTUMN, 13), (SPRING, 11)])
def test_a_night_on_which_the_clocks_change_has_its_real_hours(beside, first, hours):
    data = known(rota(first, (2, '20:00', '08:00')), first)
    assert over(data, maximum(hours - 1, 2, beside, first=first)) == {hours} and over(data, maximum(hours, 2, beside, first=first)) == set()


@BESIDE
def test_work_outside_the_department_counts(beside):
    """Eight hours here and four elsewhere on one day."""
    data = known(rota(WINTER, (0, '08:00', '16:00')))
    a, b = (instant(date.fromisoformat(WINTER), clock, ZONE) for clock in ('17:00', '21:00'))
    data['availability'] = [{'id': uid('elsewhere'), 'person_id': uid('p0'), 'kind': 'external_commitment', 'start': a.isoformat(), 'end': b.isoformat()}]
    assert most(data, 'scheduled_hours', 1, [(a, b)]) == 12
    assert over(data, maximum(10, 1, beside)) == {12} and over(data, maximum(12, 1, beside)) == set()


@BESIDE
@pytest.mark.parametrize('narrowed', [{'weekdays': [0, 1, 2, 3, 4]}, {}], ids=['Monday to Friday', 'every day'])
def test_work_recorded_outside_the_rota_on_a_narrowed_line_answers_as_for_a_maximum_alone(beside, narrowed):
    """A record has only times. A line that counts chosen weekdays cannot tell whether it counts, up to 31 days away, and says so
    as an error; both schedulers leave the duty open. Without a filter the record simply counts."""
    policy = maximum(40, 7, beside)
    policy['definition']['rule']['lines'][0].update(narrowed)
    data, empty = (known(rota(WINTER, (0, '08:00', '16:00'), placed=placed)) for placed in (True, False))
    for each in (data, empty):
        work_elsewhere(each, 26, '08:00', '16:00', 'recorded')
    codes = {x['code'] for x in evaluate({**data, 'policies': [policy]})['findings'] if x['rule_id'] == policy['id'] and x['severity'] == 'error'}
    assert codes == ({'EXTERNAL_CLASSIFICATION_UNKNOWN'} if narrowed else set())
    for engine in (cp_sat, greedy):
        assert len(engine({**copy.deepcopy(empty), 'policies': [policy]}, 5, deterministic=True)['additions']) == (0 if narrowed else 1)


def test_the_minimum_keeps_its_calendar_days():
    """At least 9 hours in every calendar day, over one night: 4 hours on its first day and 8 on its second."""
    data, policy = known(rota(WINTER, (0, '20:00', '08:00'))), maximum(24, 1, {'min': 9})
    short = {x['detail']['actual'] for x in evaluate({**copy.deepcopy(data), 'policies': [policy]})['findings'] if x['code'] == 'QUOTA_BELOW_MINIMUM'}
    assert {4, 8} <= short and 12 not in short


@pytest.mark.parametrize('quota', [{'overtime': 'only'}, {'participation': ['staff']}, {'assignment_type_ids': [uid('day')]}])
def test_a_maximum_only_a_quota_can_count_stays_one(quota):
    """Overtime only and the quota's own filters: a limit has no such setting (agreed for issues 4634 and 4635)."""
    from packages.domain.rule_lines import expand
    kinds = {copied['definition']['rule']['kind'] for copied in expand(maximum(8, 1, {'min': 0}, **quota))}
    assert kinds == {'block_quota'}


@MEASURES
@pytest.mark.parametrize('days', [2, 7, 14])
def test_the_check_agrees_with_the_judge_on_random_rotas(days, measure):
    broken = 0
    for seed in range(20):
        rnd = Random(f'{days}:{measure}:{seed}')
        clocks, duties, free = [('08:00', '16:00', 8, 16), ('14:00', '22:00', 14, 22), ('20:00', '08:00', 20, 32)], [], -99
        for day in range(20):
            start, end, a, b = rnd.choice(clocks)
            if rnd.random() < .7 and day * 24 + a >= free + 11:
                duties.append((day, start, end))
                free = day * 24 + b
        data = known(rota(WINTER, *duties))
        truth, value = most(data, measure, days), rnd.choice([1, 2, 5, 9] if measure == 'duties' else [8, 16, 40, 72])
        for beside in ({}, {'min': 0}, {'target': 1}):
            said = over(data, maximum(value, days, beside, measure))
            assert bool(said) is (truth > value) and (not said or max(said) == pytest.approx(truth, abs=1e-3)), (seed, beside, truth, value)
        broken += truth > value
    assert 0 < broken < 20


@ENGINES
@BESIDE
def test_no_scheduler_goes_over(engine, beside):
    nights = known(rota(WINTER, *((day, '20:00', '08:00') for day in (0, 3, 6)), placed=False))
    assert [scheduled(engine, nights, maximum(value, 2, beside))[1] for value in (8, 12)] == [0, 3]
    both = known(rota(WINTER, (3, '14:00', '22:00'), (10, '06:00', '14:00'), placed=False))
    filled, count = scheduled(engine, both, maximum(12, 7, beside))
    assert (count, most(filled, 'scheduled_hours', 7)) == (1, 8)


# ---- One line with both numbers answers exactly like the same rule written as two lines ----------------------------

MUST, ADVICE, BLANK = 'mandatory', 'high', None


def whole(number, value, strength, who, days, measure, n):
    dates = {'starts_on': '2026-11-01', 'ends_on': '2027-05-01'} if number != 'max' else {}
    return {'id': uid(f'{number}-{n}'), 'numbers': {number: {'value': value, 'level': strength}}, 'measure': measure,
            'period': {**({'kind': 'rolling', 'days': days} if days else {'kind': 'calendar_week'}), **dates}, **({'who': who} if who else {})}


def together(low, high):
    """The two lines in one: the minimum's or target's own line, with the maximum on it."""
    return {**low, 'numbers': {**low['numbers'], **high['numbers']}}


def rule_of(*lines, exception=False):
    definition = PolicyDefinition.model_validate({'exception_allowed': exception, 'rule': {'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2,
                                                                                         'lines': copy.deepcopy(list(lines))}}, context={'historical': True}).model_dump(mode='json')
    return {**limit(8, ANY_24), 'definition': definition}


def bare(value):
    """A finding's detail without the lines it names, which are other lines in the two forms."""
    if isinstance(value, dict):
        return {key: bare(part) for key, part in value.items() if key not in ('line', 'line_id', 'lines', 'rule_tier', 'slot')}
    return [bare(part) for part in value] if isinstance(value, (list, tuple)) else value


def answers(data, policy):
    """Every finding of the rule, once for each time it is said (a list: twice is not once), without the line it names."""
    return sorted((x['code'], x['severity'], x['person_id'] or '', x['shift_id'] or '', x['start'], x['end'],
                   str(bare(x['detail'] or {})))
                  for x in evaluate({**copy.deepcopy(data), 'policies': [policy]})['findings'] if x['rule_id'] == policy['id'])


def drawn_rule(rnd, exception):
    """One to three lines, for everyone, the rank or the person, each with a maximum beside a minimum or a target; any
    strength, a blank one and "no limit" among them. The same rule in one line each and in two."""
    everyone, rank, person = None, {'conditions': [{'field': 'category_ids', 'values': [RANK]}]}, {'conditions': [{'field': 'person_ids', 'values': [uid('p0')]}]}
    measure, days, other = rnd.choice(['scheduled_hours', 'duties']), None if exception else rnd.choice([2, 3, 7, None]), 'min' if exception else rnd.choice(['min', 'target'])  # None: a calendar week
    unit, one, two = 1 if measure == 'duties' else 8, [], []
    for n, who in enumerate(rnd.sample([everyone, rank, person], rnd.randint(1, 3))):
        low = whole(other, unit, 'medium' if other == 'target' else rnd.choice([MUST, ADVICE]), who, days, measure, n)
        high = whole('max', rnd.choice([None, unit, 2 * unit, 3 * unit]), rnd.choice([MUST, MUST, ADVICE, BLANK]), who, days, measure, n)
        one.append(together(low, high))
        two += [low, high]
    return rule_of(*one, exception=exception), rule_of(*two, exception=exception)


@pytest.mark.parametrize('exception', [False, True], ids=['as it is', 'with an approved exception'])
def test_one_line_with_both_numbers_answers_like_two_lines(exception):
    """The maximum moves to its one meaning, the other number keeps its answer, and no breach is said twice. (An exception can
    be approved for a week only: a rolling quota allows none.)"""
    told = 0
    for seed in range(60):
        rnd = Random(f'both:{exception}:{seed}')
        data = known(rota(WINTER, *((day, *rnd.choice([('08:00', '16:00'), ('20:00', '08:00')])) for day in range(0, 12, 2) if rnd.random() < .8), (13, '08:00', '16:00')))
        one, two = drawn_rule(rnd, exception)
        if exception:
            data['exceptions'] = [{'id': uid('exception'), 'status': 'approved', 'policy_id': one['id'], 'policy_revision': one['revision'], 'person_id': uid('p0'),
                                   'starts_on': WINTER, 'ends_on': '2027-01-18'}]
        said = answers(data, two)
        assert answers(data, one) == said, seed
        told += any(row[0] in ('MAX_HOURS', 'MAX_DUTIES') for row in said)
    assert told > 15


def test_a_maximum_looks_back_over_its_first_counting_day_as_one_that_stands_alone():
    """A night that began the evening before the first counting day still belongs to the 48 hours around the next duty."""
    data = known(rota(WINTER, (1, '20:00', '04:00'), (2, '10:00', '18:00')))
    first = str(date.fromisoformat(WINTER) + timedelta(days=2))
    alone, beside = maximum(12, 2), maximum(12, 2, {'min': 0})
    alone['definition']['rule']['lines'][0]['starts_on'] = first
    beside['definition']['rule']['lines'][0]['settings']['block_quota']['starts_on'] = first
    assert over(data, beside) == over(data, alone) == {16}


@ENGINES
@pytest.mark.parametrize('blank', [None, 'max', 'min'], ids=['no blank strength', 'the maximum blank', 'the minimum blank'])
@BESIDE
def test_a_week_with_work_elsewhere_stops_in_the_check_and_in_both_schedulers(engine, beside, blank):
    """At most 48 hours, 40 here and 10 elsewhere: found, and never scheduled, whatever stands beside the maximum. A blank
    strength takes that of the broader line, here a must for everybody with a number nobody reaches."""
    def week(value, level, who=None, numbers=None):
        policy = maximum(value, 7, numbers if numbers is not None else beside)
        row = policy['definition']['rule']['lines'][0]
        if 'block_quota' in row['settings']:
            row['settings']['block_quota'].update(window_alignment='calendar_week', window_days=None)
        else:
            row['settings'] = {'max_hours': {'window': 'week'}}
        if who:
            row.update(id=uid('person-line'), who=who)
        for key, number in row['numbers'].items():
            number['level'] = None if key == level else number['level']
        return policy
    policy = week(48, blank)
    if blank:
        broad = week(100, None)['definition']['rule']['lines'][0]
        policy = week(48, blank, {'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [uid('p0')]}]})
        policy['definition']['rule']['lines'].insert(0, broad)

    def with_work_elsewhere(data):
        day = date.fromisoformat(WINTER) + timedelta(days=5)
        data['availability'] = [{'id': uid('elsewhere'), 'person_id': uid('p0'), 'kind': 'external_commitment',
                                 'start': instant(day, '08:00', ZONE).isoformat(), 'end': instant(day, '18:00', ZONE).isoformat()}]
        return data
    five = [(day, '08:00', '16:00') for day in range(5)]
    assert over(with_work_elsewhere(known(rota(WINTER, *five))), policy) == {50}
    assert scheduled(engine, with_work_elsewhere(known(rota(WINTER, *five, placed=False))), policy)[1] == 4


@pytest.mark.parametrize('beside', [{}, {'min': 0}], ids=['alone', 'a range'])
def test_an_older_quota_says_the_same(beside):
    """A rule from before the catalogue, a quota by itself: its maximum has the same meaning, its minimum its own."""
    body = {'kind': 'block_quota', 'metric': 'scheduled_hours', 'window_days': 7, 'starts_on': '2026-11-01', 'ends_on': '2027-05-01',
            **({'comparison': 'range', 'amount': 0, 'maximum_amount': 15} if beside else {'comparison': 'maximum', 'amount': 15})}
    policy = {**limit(8, ANY_24), 'kind': 'block_quota', 'definition': PolicyDefinition.model_validate({'rule': body, 'severity': 'mandatory'}).model_dump(mode='json')}
    assert over(ends(('14:00', '22:00'), ('06:00', '14:00'), 7), policy) == {16}


@BESIDE
def test_a_finding_says_what_this_rota_does_not_show(beside):
    """How much of the count lies elsewhere, the amount alone, and that a day in it is longer or shorter."""
    told = lambda data, policy: [x['detail'] for x in evaluate({**copy.deepcopy(data), 'policies': [policy]})['findings'] if x['rule_id'] == policy['id'] and x['code'] == 'MAX_HOURS']  # noqa: E731
    data = known(rota(WINTER, (0, '08:00', '16:00')))
    policy = maximum(10, 2, beside)
    here = told(known(rota(WINTER, (0, '08:00', '20:00'))), policy)
    assert here and not any(set(detail) & {'elsewhere', 'clock_change'} for detail in here)
    data['availability'] = [{'id': uid('elsewhere'), 'person_id': uid('p0'), 'kind': 'external_commitment', 'note': 'Synthetic place',
                             'start': instant(date.fromisoformat(WINTER), '17:00', ZONE).isoformat(), 'end': instant(date.fromisoformat(WINTER), '21:00', ZONE).isoformat()}]
    there = told(data, policy)
    assert {detail['elsewhere'] for detail in there} == {4} and 'Synthetic place' not in str(there)
    for first, hour in ((AUTUMN, 1), (SPRING, -1)):
        assert {detail['clock_change'] for detail in told(known(rota(first, (2, '20:00', '08:00')), first), maximum(10, 2, beside, first=first))} == {hour}


# ---- Which line replaces which stays as it was ---------------------------------------------------------------------

PERSON = {'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [uid('p0')]}]}


def person_beside_everyone(broad, narrow, *, week=False, strength=MUST, version=2):
    """Everyone's line and one person's: (maximum, what stands beside it)."""
    policy, rows = None, []
    for name, (value, beside) in (('everyone', broad), ('one', narrow)):
        policy = maximum(value, 7, beside, version=version)
        row = policy['definition']['rule']['lines'][0]
        if week and 'block_quota' in row['settings']:
            row['settings']['block_quota'].update(window_alignment='calendar_week', window_days=None)
        elif week:
            row['settings'] = {'max_hours': {'window': 'week'}}
        row.update({'id': uid(name)}, **({'who': PERSON} if name == 'one' else {}))
        rows.append(row)
    rows[1]['numbers']['max']['level'] = strength
    policy['definition']['rule']['lines'] = rows
    return policy


def asked(policy):
    """The pairs Needs attention names as both holding."""
    would = {uid('everyone'): {uid('p0'), uid('p1')}, uid('one'): {uid('p0')}}
    return [(row['line_ids'], row['people'], [fix['kind'] for fix in row['fixes']]) for row in attention([policy], would, WINTER) if row['kind'] == 'both']


BOTH = [([uid('everyone'), uid('one')], 1, ['acknowledge'])]
SIX_DAYS = [(day, '08:00', '16:00') for day in range(6)]  # 48 hours
RANGE, AIM = {'min': 0}, {'target': 1}


@VERSIONS
@pytest.mark.parametrize('broad,narrow', [((40, {}), (60, RANGE)), ((40, {}), (60, AIM)), ((40, RANGE), (60, {}))])
@pytest.mark.parametrize('strength', [MUST, BLANK, ADVICE])
def test_a_maximum_beside_another_number_does_not_lift_the_broader_one(version, broad, narrow, strength):
    """Over a run of days the page always said that both apply, and the person was held to 40. That stays, and Needs
    attention asks once. Advice lifts nothing, so there is nothing to ask."""
    policy = person_beside_everyone(broad, narrow, strength=strength, version=version)
    assert over(known(rota(WINTER, *SIX_DAYS)), policy) == {48}
    assert asked(policy) == ([] if strength == ADVICE else BOTH)


@pytest.mark.parametrize('broad,narrow,week', [
    ((40, {}), (60, {}), False), ((40, RANGE), (60, RANGE), False), ((40, {}), (60, RANGE), True), ((40, RANGE), (60, {}), True)],
    ids=['both alone', 'both beside a minimum', 'a week, the person beside', 'a week, everyone beside'])
def test_a_line_that_always_replaced_the_broader_maximum_still_does(broad, narrow, week):
    policy = person_beside_everyone(broad, narrow, week=week)
    assert over(known(rota(WINTER, *SIX_DAYS)), policy) == set() and asked(policy) == []


def test_a_stricter_maximum_beside_another_number_asks_nothing():
    """The person's 30 binds with or without everyone's 40."""
    policy = person_beside_everyone((40, {}), (30, RANGE))
    assert asked(policy) == [] and over(known(rota(WINTER, *SIX_DAYS[:4])), policy) == {32}


# ---- The page keeps showing the maximum ----------------------------------------------------------------------------

def weekly_lines(*lines):
    """Weekly lines of one rule: (numbers, for one person)."""
    rows = []
    for n, (numbers, own) in enumerate(lines):
        policy = maximum(48, 7, RANGE)
        row = policy['definition']['rule']['lines'][0]
        row['settings']['block_quota'].update(window_alignment='calendar_week', window_days=None)
        row.update({'id': uid(f'shown-{n}'), 'numbers': {key: {'value': value, 'level': 'medium' if key == 'target' else MUST} for key, value in numbers.items()}},
                   **({'who': PERSON} if own else {}))
        rows.append(row)
    policy['definition']['rule']['lines'] = rows
    return policy


@pytest.mark.parametrize('lines,said', [
    ([({'min': 20, 'max': 48}, False)], [('minimum', 20, 'below_minimum'), ('maximum', 48, 'met')]),
    ([({'target': 30, 'max': 8}, False)], [('maximum', 8, 'above_maximum'), ('target', 30, 'below_target')]),
    ([({'min': 8, 'target': 30, 'max': 48}, False)], [('maximum', 48, 'met'), ('minimum', 8, 'met'), ('target', 30, 'below_target')]),
    ([({'min': 0, 'max': 48}, False), ({'min': 20}, True)], [('maximum', 48, 'met'), ('minimum', 20, 'below_minimum')]),
    ([({'min': 0, 'max': 48}, False), ({'min': 20, 'max': 60}, True)], [('maximum', 60, 'met'), ('minimum', 20, 'below_minimum')]),
    ([({'min': 0, 'max': 48}, False), ({'min': 20, 'max': None}, True)], [('minimum', 20, 'below_minimum')]),
], ids=['a minimum', 'a target', 'both', 'a minimum of their own', 'both of their own', 'no limit of their own'])
def test_the_page_shows_the_maximum_that_holds_beside_a_minimum_or_a_target(lines, said):
    """"16 of 48 hours" stays in the table and behind the name: the maximum that holds for the person, once."""
    report = evaluate({**known(rota(WINTER, (0, '08:00', '16:00'), (1, '08:00', '16:00'))), 'policies': [weekly_lines(*lines)]})['quota_report']
    rows = [row for row in shown_rows(report['rows']) if row['starts_on'] == WINTER]
    assert sorted((row['comparison'], row['amount'], row['status']) for row in rows) == sorted(said)
    assert {row['actual'] for row in rows} == {16} and not any('limit' in row for row in rows)
    assert all(row['comparison'] != 'maximum' for row in report['rows'])
    exported = [(row['comparison'], float(row['amount'])) for row in csv.DictReader(io.StringIO(quota_csv(report, 'p', 1).lstrip('\ufeff'))) if row['starts_on'] == WINTER]
    assert sorted(exported) == sorted((row['comparison'], row['amount']) for row in rows)


def shown_maximum(data, policy):
    """{first day of a period: the row of the maximum} as the page shows it, and what the check reports for the same line."""
    checked = evaluate({**copy.deepcopy(data), 'policies': [policy]})
    said = [x for x in checked['findings'] if x['rule_id'] == policy['id'] and x['code'] in ('MAX_HOURS', 'MAX_DUTIES')]
    return {row['starts_on']: row for row in shown_rows(checked['quota_report']['rows']) if row['comparison'] == 'maximum'}, said


def work_elsewhere(data, day, start, end, how):
    """One more duty that this rota does not show: recorded outside the rota, or in another department."""
    a, b = (instant(date.fromisoformat(WINTER) + timedelta(days=day), clock, ZONE).isoformat() for clock in (start, end))
    if how == 'recorded':
        data.setdefault('availability', []).append({'id': uid(f'away-{day}'), 'person_id': uid('p0'), 'kind': 'external_commitment', 'start': a, 'end': b})
        return
    kind = uid('type elsewhere')
    data['types'][kind] = {**copy.deepcopy(next(iter(data['types'].values()))), 'id': kind, 'department_id': uid('other department')}
    shift = copy.deepcopy(next(s for s in data['shifts'] if s['participants']))
    shift.update(id=uid(f'away-{day}'), assignment_type_id=kind, start=a, end=b, workspace_id=uid('their rota'))
    shift['participants'][0].update(id=uid(f'away-place-{day}'), start=a, end=b)
    data['shifts'].append(shift)


def weekly(policy, week):
    if week:
        policy['definition']['rule']['lines'][0]['settings']['block_quota'].update(window_alignment='calendar_week', window_days=None)
    return policy


@pytest.mark.parametrize('week', [True, False], ids=['a calendar week', 'any 7 days'])
@pytest.mark.parametrize('away', [None, 'recorded', 'another department'])
@pytest.mark.parametrize('measure,here,more', [('scheduled_hours', 40, 8), ('duties', 5, 1)])
def test_the_totals_show_what_the_check_counts(measure, here, more, away, week):
    """40 hours here and 8 elsewhere, at most 44: the check says 48 of 44, and so do the totals. Never "met" beside a breach."""
    data = known(rota(WINTER, *((day, '08:00', '16:00') for day in range(5))))
    if away:
        work_elsewhere(data, 5, '08:00', '16:00', away)
    count = here + (more if away else 0)
    for most, over in ((count, False), (count - 1, True)):
        rows, said = shown_maximum(data, weekly(maximum(most, 7, {'min': 0}, measure), week))
        row = rows[WINTER]
        assert (row['actual'], row['amount'], row['status']) == (count, most, 'above_maximum' if over else 'met')
        assert row['difference'] == count - most and row['display'] == f'{count} of {most}' and row.get('elsewhere') == (more if away else None)
        assert bool(said) == over and {x['detail']['actual'] for x in said} <= {count}
        assert {x['detail'].get('elsewhere') for x in said if x['start'][:10] == WINTER} <= {more if away else None}


@pytest.mark.parametrize('week', [True, False], ids=['a calendar week', 'any 7 days'])
@pytest.mark.parametrize('away', ['recorded', 'another department'])
@pytest.mark.parametrize('measure,count,most', [('scheduled_hours', 48, 44), ('duties', 6, 5)])
def test_the_totals_tell_nothing_of_work_elsewhere_where_the_check_does_not(measure, count, most, away, week):
    """Too much work elsewhere, and no duty here in that week: 0 of 44, and no word of the rest. With a duty here both say 48 of 44."""
    policy = weekly(maximum(most, 7, {'min': 0}, measure), week)
    for here in (False, True):
        data = known(rota(WINTER, (15, '08:00', '16:00'), *([(5, '08:00', '16:00')] if here else [])))
        for day in range(5 if here else 6):
            work_elsewhere(data, day, '08:00', '16:00', away)
        rows, said = shown_maximum(data, policy)
        row, told = rows[WINTER], [x for x in said if x['start'][:10] == WINTER]
        assert (row['actual'], row['amount'], row['status'], bool(told)) == ((count, most, 'above_maximum', True) if here else (0, most, 'met', False))
        assert ('elsewhere' in row) == here


@pytest.mark.parametrize('week', [True, False], ids=['a calendar week', 'any 7 days'])
@pytest.mark.parametrize('away', [None, 'recorded', 'another department'])
def test_duties_in_a_neighbouring_rota_of_the_department_count_in_both_rows(away, week):
    """Two duties in the department's neighbouring rota and none here: 2 in both rows, and no word of five hours elsewhere. With a
    duty here everything counts, as in the check."""
    policy = weekly(maximum(2, 7, {'min': 0}, 'duties'), week)
    for here in (False, True):
        data = known(rota(WINTER, (15, '08:00', '16:00'), *([(4, '08:00', '16:00')] if here else [])))
        for day in (1, 2):
            shift = copy.deepcopy(data['shifts'][0])
            shift.update(id=uid(f'neighbour-{day}'), workspace_id=uid('neighbouring rota'), start=instant(date.fromisoformat(WINTER) + timedelta(days=day), '08:00', ZONE).isoformat(),
                         end=instant(date.fromisoformat(WINTER) + timedelta(days=day), '16:00', ZONE).isoformat())
            shift['participants'][0].update(id=uid(f'neighbour-place-{day}'), start=shift['start'], end=shift['end'])
            data['shifts'].append(shift)
        data['quota_context']['publications'] = [{'workspace_id': uid('neighbouring rota')}]
        if away:
            work_elsewhere(data, 3, '08:00', '13:00', away)
        rows = [row for row in shown_rows(evaluate({**data, 'policies': [policy]})['quota_report']['rows']) if row['starts_on'] == WINTER]
        assert {row['comparison']: row['actual'] for row in rows} == {'minimum': 2 + here, 'maximum': 2 + here + (here and bool(away))}
        assert [row.get('elsewhere') for row in rows if row['comparison'] == 'maximum'] == [1 if here and away else None]


@MEASURES
@pytest.mark.parametrize('days,week', [(7, True), (7, False), (2, False), (1, False)], ids=['a calendar week', 'any 7 days', 'any 2 days', 'one day'])
def test_the_totals_and_the_check_agree_on_random_rotas(days, week, measure):
    """Each breach the check reports is in the row of the period in which it begins, with the same amount; a row says "above" only
    where that much work is really there."""
    broken = 0
    for seed in range(25):
        rnd = Random(f'totals:{days}{week}{measure}{seed}')
        clocks = [('08:00', '16:00'), ('14:00', '22:00'), ('20:00', '08:00')]
        data = known(rota(WINTER, *((day, *rnd.choice(clocks)) for day in range(0, 14, rnd.choice([1, 2])) if rnd.random() < .7), (13, '08:00', '16:00')))
        for day in rnd.sample(range(1, 13), 2):
            work_elsewhere(data, day, '16:30', '19:30', rnd.choice(['recorded', 'another department']))
        most = rnd.randint(1, 3) * (days if days < 7 else 2) * (6 if measure == 'scheduled_hours' else 1)
        rows, said = shown_maximum(data, weekly(maximum(most, days, {'min': 0}, measure), week))
        for finding in said:
            begins = str(aware(finding['start']).astimezone(ZoneInfo(ZONE)).date())
            if begins in rows:
                assert rows[begins]['status'] == 'above_maximum' and rows[begins]['actual'] >= finding['detail']['actual'], (seed, begins)
        for begins, row in rows.items():
            assert (row['status'] == 'above_maximum') == (row['actual'] > most), (seed, begins)
            told = [x['detail']['actual'] for x in said if str(aware(x['start']).astimezone(ZoneInfo(ZONE)).date()) == begins]
            if week or days == 1:
                assert told == ([row['actual']] if row['actual'] > most else []), (seed, begins)
        assert said or all(row['status'] == 'met' for row in rows.values()), seed
        broken += bool(said)
    assert broken > 5


def changing(first, later, day, week, measure='scheduled_hours', days=7):
    """Everyone at most `first` until this day and at most `later` from it on (None: no line after it), both at least 0; one
    person has only a minimum of their own, so their row shows the limit that everyone has."""
    policy = weekly(maximum(first, days, {'min': 0}, measure), week)
    rule, on = policy['definition']['rule'], str(date.fromisoformat(WINTER) + timedelta(days=day))
    [until] = rule['lines']
    own = {**copy.deepcopy(until), 'id': uid('own minimum'), 'who': PERSON, 'numbers': {'min': {'value': 1, 'level': MUST}}}
    after = {**copy.deepcopy(until), 'id': uid('later'), 'starts_on': on}
    after['numbers']['max']['value'] = later
    rule['lines'] = [{**until, 'ends_on': on}, *([after] if later is not None else []), own]
    return policy


@pytest.mark.parametrize('week', [True, False], ids=['calendar weeks', 'any 7 days'])
def test_the_totals_show_the_limit_that_is_in_force(week):
    """48 until the second Monday, 40 from it on. 40 hours in the first week are 40 of 48, never 0 of the 40 that comes later."""
    data = known(rota(WINTER, *((day, '08:00', '16:00') for day in (0, 1, 2, 3, 4, 7, 8, 9, 10, 11))))
    rows, said = shown_maximum(data, changing(48, 40, 7, week))
    assert not said
    assert [(rows[day]['actual'], rows[day]['amount'], rows[day]['status']) for day in (WINTER, '2027-01-18')] == [(40, 48, 'met'), (40, 40, 'met')]
    rows, said = shown_maximum(data, changing(48, None, 7, week))
    assert rows[WINTER]['amount'] == 48 and '2027-01-18' not in rows and not said  # it ends and nothing follows: no maximum


@pytest.mark.parametrize('week', [True, False], ids=['a calendar week', 'any 7 days'])
@pytest.mark.parametrize('days,clock,shown,found', [
    (range(5), '16:00', (40, 40, 'met'), set()),
    (range(3), '22:00', (42, 48, 'met'), set()),  # nothing from Thursday on: the 40 asks nothing
    ((3, 4, 5), '22:00', (42, 40, 'above_maximum'), {(42, 40)}),
    (range(6), '15:40', (46, 40, 'above_maximum'), {(46, 40)}),
    (range(6), '16:30', (51, 40, 'above_maximum'), {(51, 40), (51, 48)}),
], ids=['40 hours', 'all before the change', 'all after it', '46 hours', '51 hours'])
def test_the_week_in_which_the_limit_changes_shows_the_number_the_check_uses(week, days, clock, shown, found):
    """48 until Thursday, 40 from it on. Each limit counts the whole week if it has a duty under it; the broken one is shown, then the stricter."""
    rows, said = shown_maximum(known(rota(WINTER, *((day, '08:00', clock) for day in days))), changing(48, 40, 3, week))
    assert (rows[WINTER]['actual'], rows[WINTER]['amount'], rows[WINTER]['status']) == shown
    told = {(x['detail']['actual'], x['detail']['maximum']) for x in said if x['start'][:10] == WINTER or not week}
    assert told == found if week else found <= told and bool(found) == bool(told)  # any 7 days: also the windows of other days


def test_a_rolling_window_that_reaches_a_later_limit_shows_it():
    """From Monday 14:00 to Monday 14:00: the last duty is under the limit that begins on that second Monday."""
    data = known(rota(WINTER, *((day, '14:00', '22:00') for day in range(5)), (7, '06:00', '14:00')))
    rows, said = shown_maximum(data, changing(60, 40, 7, False))
    assert (48, 40) in {(x['detail']['actual'], x['detail']['maximum']) for x in said if x['start'][:10] == WINTER}
    assert (rows[WINTER]['actual'], rows[WINTER]['amount'], rows[WINTER]['status']) == (48, 40, 'above_maximum')


@MEASURES
@pytest.mark.parametrize('week', [True, False], ids=['calendar weeks', 'any 7 days'])
def test_the_totals_and_the_check_agree_where_the_limit_changes_on_a_date(week, measure):
    """Random rotas with work elsewhere, judged by hand for calendar weeks: a limit asks something of a week if a duty here is on
    one of its days in it, and then it counts the whole week, work elsewhere too."""
    broken, worth = 0, 8 if measure == 'scheduled_hours' else 1
    for seed in range(40):
        rnd = Random(f'change:{week}{measure}{seed}')
        here, away = [sorted(rnd.sample(range(21), rnd.randint(size, size + 6))) for size in (4, 0)]
        away = [day for day in away if day not in here]
        data = known(rota(WINTER, *((day, '08:00', '16:00') for day in here)))
        for day in away:
            work_elsewhere(data, day, '08:00', '16:00', rnd.choice(['recorded', 'another department']))
        change, first, later = rnd.randint(1, 20), rnd.randint(2, 6), rnd.choice([None, 1, 2, 3, 4, 5])
        rows, said = shown_maximum(data, changing(first * worth, later if later is None else later * worth, change, week, measure))
        for monday in (0, 7, 14) if week else ():
            inside, count = range(monday, monday + 7), sum(monday <= day < monday + 7 for day in (*here, *away))
            limits = [(most, days) for most, days in ((first, range(-99, change)), (later, range(change, 99))) if most and any(day in days for day in inside)]
            asked = sorted(most for most, days in limits if any(day in days and day in inside for day in here))
            above, row = [most for most in asked if count > most], rows.get(str(date.fromisoformat(WINTER) + timedelta(days=monday)))
            want = (count, (above or asked)[0], bool(above)) if asked else (0, min(most for most, _ in limits), False) if limits else None
            assert (row and (row['actual'], row['amount'], row['status'] == 'above_maximum')) == (want and (want[0] * worth, want[1] * worth, want[2])), (seed, monday)
        for begins, row in rows.items():
            told = {(x['detail']['actual'], x['detail']['maximum']) for x in said if str(aware(x['start']).astimezone(ZoneInfo(ZONE)).date()) == begins}
            assert not told or row['status'] == 'above_maximum' and row['actual'] >= max(told)[0], (seed, begins)
            assert (row['status'] == 'above_maximum') == (row['actual'] > row['amount']), (seed, begins)
        assert said or all(row['status'] == 'met' for row in rows.values()), seed
        broken += bool(said)
    assert broken > 8


def test_a_limit_for_each_clinic_shows_that_clinics_own_count():
    data = known(rota(WINTER, *((day, '08:00', '16:00') for day in range(5))))
    second = uid('second clinic')
    data['services'][second] = {**data['services'][CLINIC], 'id': second, 'name': 'Second synthetic clinic'}
    for shift in data['shifts'][:2]:
        shift['service_ids'] = [second]
    policy = weekly(maximum(2, 7, {'min': 0}, 'duties'), True)
    policy['definition']['rule']['lines'][0]['where'] = {'match': 'all', 'conditions': [
        {'field': 'service_ids', 'op': 'any', 'values': [CLINIC, second], 'count': 'each'}]}
    rows = [row for row in shown_rows(evaluate({**data, 'policies': [policy]})['quota_report']['rows']) if row['comparison'] == 'maximum' and row['starts_on'] == WINTER]
    assert sorted((row['count_bucket'][0][1] == second, row['actual'], row['status']) for row in rows) == [(False, 3, 'above_maximum'), (True, 2, 'met')]


def test_a_file_says_how_much_of_the_count_is_outside_the_rota():
    data = known(rota(WINTER, *((day, '08:00', '16:00') for day in range(5))))
    policy = weekly(maximum(44, 7, {'min': 20}), True)

    def rows():
        text = quota_csv(evaluate({**copy.deepcopy(data), 'policies': [policy]})['quota_report'], 'p', 1)
        return {row['comparison']: row for row in csv.DictReader(io.StringIO(text.lstrip('\ufeff'))) if row['starts_on'] == WINTER}
    assert 'elsewhere' not in rows()['maximum']
    work_elsewhere(data, 5, '08:00', '16:00', 'recorded')
    told = rows()
    assert [(told[key]['actual'], told[key]['status'], told[key]['elsewhere']) for key in ('minimum', 'maximum')] == [('40.0', 'met', ''), ('48.0', 'above_maximum', '8.0')]


@pytest.mark.parametrize('overtime,word', [('include', ''), ('exclude', 'non-overtime ')])
@pytest.mark.parametrize('week,period', [(True, 'a week'), (False, 'in any 7 days')])
@pytest.mark.parametrize('measure,unit', [('scheduled_hours', 'hours'), ('duties', 'duties')])
@pytest.mark.parametrize('beside,said', [({'min': 20}, ['between 20 and 48']), ({'min': 20, 'target': 30}, ['between 20 and 48']), ({'target': 30}, ['aim for 30', 'at most 48'])],
                         ids=['a minimum', 'both', 'a target'])
def test_the_explanation_says_each_number_once(beside, said, measure, unit, week, period, overtime, word):
    data = known(rota(WINTER, (0, '08:00', '16:00')))
    policy = weekly(maximum(48, 7, beside, measure, overtime=overtime), week)
    [rule] = explain_rules({**data, 'policies': [policy]})['rules']
    assert sorted(row['number'] for row in rule['sentences']) == [f'{number} {word}{unit}' for number in said]
    assert all(row['text'].startswith(f"Everyone: {row['number']} {period} (") and row['cell'].startswith(f"{row['number']} {period}") for row in rule['sentences'])
    assert 'scheduled_hours' not in str(rule['sentences']) and rule['summary_short'].count(unit) == 1


@pytest.mark.parametrize('week', [True, False], ids=['a calendar week', 'any 7 days'])
def test_only_the_page_reads_the_maximum_it_is_shown(week, monkeypatch):
    """The report, the score, the solver's model and both schedulers' rotas are the same with and without it."""
    policy = weekly_lines(({'min': 0, 'target': 24, 'max': 32}, False), ({'min': 0}, True))
    if not week:
        for row in policy['definition']['rule']['lines']:
            row['settings']['block_quota'].update(window_alignment='rolling', window_days=7)
    full = {**known(rota(WINTER, *SIX_DAYS)), 'policies': [policy]}
    empty = {**known(rota(WINTER, *SIX_DAYS, placed=False)), 'policies': [policy]}

    def everything():
        checked = evaluate(copy.deepcopy(full))
        made = [engine(copy.deepcopy(empty), 5, deterministic=True) for engine in (cp_sat, greedy)]
        for result in (checked, *(run['validation'] for run in made)):
            shown.append(any('limit' in row for row in result['quota_report']['rows']))
            for row in result['quota_report']['rows']:
                row.pop('limit', None)
        return [checked, schedule_score(copy.deepcopy(full), checked), canonical_model(copy.deepcopy(empty)),
                *([run['status'], [(row['shift_id'], row['participant']['person_id']) for row in run['additions']], run['validation']] for run in made)]
    shown = []
    with_it = everything()
    assert all(shown)
    monkeypatch.setattr(quotas, '_limits_beside', lambda active, rows: {})
    shown.clear()
    assert everything() == with_it and not any(shown)


@pytest.mark.parametrize('blocks,people', [([(0, 7), (7, 14)], [None, None]), ([(0, 7), (0, 7)], ['p0', 'p1'])], ids=['two weeks', 'two people'])
def test_joining_similar_rules_does_not_start_counting_work_elsewhere(blocks, people):
    """Rules of one dated week each count this department's rota. Joined, they repeat every seven days: over a calendar week
    the same maximum would count all of a person's work, so the planner refused to join them."""
    start = date.fromisoformat(WINTER)
    data = known(rota(WINTER, *((day, '08:00', '16:00') for day in range(5))))
    a, b = (instant(start + timedelta(days=5), clock, ZONE).isoformat() for clock in ('08:00', '18:00'))
    data['availability'] = [{'id': uid('elsewhere'), 'person_id': uid('p0'), 'kind': 'external_commitment', 'start': a, 'end': b}]

    def rules(amount):
        for n, ((first, last), person) in enumerate(zip(blocks, people)):
            dates = {'starts_on': str(start + timedelta(days=first)), 'ends_on': str(start + timedelta(days=last))}
            rule = {'kind': 'block_quota', 'metric': 'scheduled_hours', 'comparison': 'maximum', 'amount': amount, **dates}
            definition = PolicyDefinition.model_validate({'rule': rule, 'scope': {'person_id': uid(person)} if person else {}, 'severity': MUST}).model_dump(mode='json')
            yield {**limit(8, ANY_24), 'id': uid(f'week-{n}'), 'name': f'Weekly hours - {dates["starts_on"]}', 'kind': 'block_quota', 'owner': 'Test', 'source': 'Test', **dates, 'definition': definition}

    def found(policies):
        return [x['code'] for x in evaluate({**copy.deepcopy(data), 'policies': policies})['findings'] if x['severity'] == 'error']
    for amount, said in ((48, []), (39, ['QUOTA_ABOVE_MAXIMUM'])):
        apart = list(rules(amount))
        [group] = plan(apart, {'people': {uid('p0'): 'Alpha', uid('p1'): 'Beta'}}, start.weekday())
        assert len(group['rule_ids']) == 2
        one = {**group['payload'], 'id': uid('joined'), 'kind': group['kind'], 'status': 'active', 'active': True, 'revision': 1, 'department_id': DEPARTMENT}
        assert found([one]) == found(apart) == said
