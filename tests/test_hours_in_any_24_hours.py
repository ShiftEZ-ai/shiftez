"""A limit of hours "per day" counts each calendar day; one of "any 24 hours" also holds for a night across midnight.

The rota check and both schedulers are held against a count of their own here: the most hours in any 24 real hours."""
import copy
from datetime import date, timedelta
from random import Random

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as greedy
from packages.domain.rule_lines import attention
from packages.domain.time import aware
from packages.domain.validation import evaluate
from tests.rota_strategies import DEPARTMENT, instant, snapshot, uid, with_places

pytestmark = pytest.mark.unit

ZONE, WINTER, AUTUMN, SPRING = 'Europe/London', '2027-01-11', '2026-10-22', '2027-03-25'  # the clocks change on the third night of the last two
ANY_24, CALENDAR = 'any 24 hours', 'calendar day'
FULL_DAY = timedelta(hours=24)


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


def most_hours(spans):
    """The most hours of work in any 24 hours: the total only peaks where a duty starts or ends the 24 hours."""
    starts = [a for a, _ in spans] + [b - FULL_DAY for _, b in spans]
    worked = (sum((max(timedelta(0), min(b, at + FULL_DAY) - max(a, at)) for a, b in spans), timedelta(0)) for at in starts)
    return max(worked, default=timedelta(0)) / timedelta(hours=1)


def found(data, policy):
    """[(start, end, hours)] of what the rota check says is too much."""
    return [(aware(x['start']), aware(x['end']), x['detail']['actual']) for x in evaluate({**copy.deepcopy(data), 'policies': [policy]})['findings']
            if x['rule_id'] == policy['id'] and x['severity'] == 'error']


def scheduled(engine, data, policy):
    """The rota a scheduler fills, and how many places it filled."""
    result = engine({**copy.deepcopy(data), 'policies': [policy]}, 5, deterministic=True)
    assert result['validation']['valid'], result['status']
    filled = copy.deepcopy(data)
    for shift in filled['shifts']:
        shift['participants'] += [row['participant'] for row in result['additions'] if row['shift_id'] == shift['id']]
    return filled, len(result['additions'])


ENGINES = pytest.mark.parametrize('engine', [cp_sat, greedy], ids=['cp_sat', 'greedy'])
VERSIONS = pytest.mark.parametrize('version', [1, 2])
NIGHTS = [(day, '20:00', '08:00') for day in (0, 2, 4)]  # a free night between them, so that no calendar day holds two
AROUND_MIDNIGHT = [(0, '18:00', '23:00'), (1, '01:00', '06:00')]


@VERSIONS
def test_the_check_finds_every_night_in_any_24_hours_and_none_per_day(version):
    data = rota(WINTER, *NIGHTS)
    assert found(data, limit(8, CALENDAR, version)) == []  # 4 hours before midnight, 8 after it
    said = found(data, limit(8, ANY_24, version))
    for a, b in duty_spans(data):
        assert any(start <= a and b <= end and hours == 12 for start, end, hours in said), a
    assert found(data, limit(12, ANY_24, version)) == [] and found(data, limit(11.5, ANY_24, version))


@VERSIONS
def test_the_check_adds_two_short_duties_around_midnight(version):
    data = rota(WINTER, *AROUND_MIDNIGHT)
    assert found(data, limit(8, CALENDAR, version)) == []
    assert {hours for _, _, hours in found(data, limit(8, ANY_24, version))} == {10}
    assert found(data, limit(10, ANY_24, version)) == []
    # A full day between two duties: nothing to add.
    assert found(rota(WINTER, (0, '08:00', '14:00'), (1, '14:00', '20:00')), limit(6, ANY_24, version)) == []


@VERSIONS
def test_a_night_on_which_the_clocks_change_counts_its_real_hours(version):
    night = (2, '20:00', '08:00')
    assert {hours for _, _, hours in found(rota(AUTUMN, night), limit(12, ANY_24, version))} == {13}
    assert found(rota(AUTUMN, night), limit(13, ANY_24, version)) == []
    assert found(rota(SPRING, night), limit(11, ANY_24, version)) == []
    assert {hours for _, _, hours in found(rota(SPRING, night), limit(10.5, ANY_24, version))} == {11}


@ENGINES
def test_auto_schedule_keeps_any_24_hours(engine):
    nights = rota(WINTER, *NIGHTS, placed=False)
    assert scheduled(engine, nights, limit(8, CALENDAR))[1] == 3  # the limit most people do not mean for a night
    assert scheduled(engine, nights, limit(8, ANY_24))[1] == 0
    assert scheduled(engine, nights, limit(12, ANY_24))[1] == 3
    pair = rota(WINTER, *AROUND_MIDNIGHT, placed=False)
    assert [scheduled(engine, pair, limit(hours, window))[1] for hours, window in ((8, CALENDAR), (8, ANY_24), (10, ANY_24))] == [2, 1, 2]
    for first, kept, refused in ((AUTUMN, 13, 12), (SPRING, 11, 10.5)):
        night = rota(first, (2, '20:00', '08:00'), placed=False)
        assert [scheduled(engine, night, limit(hours, ANY_24))[1] for hours in (kept, refused)] == [1, 0]


def drawn(rnd):
    """Two to five duties that do not overlap, over five days, at any quarter of an hour."""
    clock = lambda quarter: f'{quarter // 4 % 24:02d}:{quarter % 4 * 15:02d}'
    duties, at = [], rnd.randrange(8, 60)
    while len(duties) < 5 and at < 4 * 96:
        length = rnd.randrange(8, 57)
        duties.append((at // 96, clock(at), clock(at + length)))
        at += length + rnd.randrange(12, 90)
    return duties


@pytest.mark.parametrize('first', [WINTER, AUTUMN, SPRING])
def test_the_check_agrees_with_a_count_of_its_own(first):
    broken = 0
    for seed in range(60):
        rnd = Random(f'{first}:{seed}')
        data, hours = rota(first, *drawn(rnd)), rnd.choice([6, 8, 10, 12, 13])
        most = most_hours(duty_spans(data))
        said = found(data, limit(hours, ANY_24))
        assert bool(said) is (most > hours), (seed, most, hours)
        assert not said or max(x[2] for x in said) == pytest.approx(most, abs=1e-3), seed
        broken += bool(said)
    assert 10 < broken < 60


@ENGINES
@pytest.mark.parametrize('first', [WINTER, AUTUMN, SPRING])
def test_no_scheduler_goes_over_in_any_24_hours(engine, first):
    left_out = 0
    for seed in range(8):
        rnd = Random(f'{first}:{seed}')
        data, hours = rota(first, *drawn(rnd), placed=False), rnd.choice([8, 10, 12])
        filled, count = scheduled(engine, data, limit(hours, ANY_24))
        assert most_hours(duty_spans(filled)) <= hours, (seed, hours)
        left_out += count < len(data['shifts'])
    assert left_out > 1


def beside(numbers, version=2, days=1):
    """The same period on a line that also has a minimum or a target: a quota, which counts calendar days."""
    dates = {'starts_on': '2027-01-11', 'ends_on': '2027-02-08'}
    counted = {'measure': 'scheduled_hours', 'period': {'kind': 'rolling', 'days': days, **dates}} if version == 2 else {
        'settings': {'block_quota': {'metric': 'scheduled_hours', 'window_alignment': 'rolling', 'window_days': days, **dates}}}
    policy = limit(8, ANY_24)
    line = {'id': uid('line'), 'numbers': {key: {'value': value, 'level': 'medium' if key == 'target' else 'mandatory'} for key, value in numbers.items()}, **counted}
    policy['definition'] = PolicyDefinition.model_validate({'rule': {'kind': 'catalogue', 'id': 'workload_limit' if version == 2 else 'hours_per_period',
                                                                    'catalogue_version': version, 'lines': [line]}}).model_dump(mode='json')
    return policy


@VERSIONS
@pytest.mark.parametrize('other', [{'min': 0}, {'target': 6}], ids=['a minimum', 'a target'])
def test_beside_a_minimum_or_a_target_the_maximum_counts_calendar_days_and_the_page_says_so(version, other):
    """What the words say (issue 4624). Whether such a maximum should count any 24 hours is issue 4633: this then changes with it."""
    data = rota(WINTER, *NIGHTS)
    data['quota_context'] = {'start': '2026-12-01T00:00:00+00:00', 'end': '2027-03-01T00:00:00+00:00', 'complete': True}
    policy = beside({**other, 'max': 8}, version)
    assert found(data, policy) == []
    assert {hours for _, _, hours in found(data, beside({**other, 'max': 7}, version))} == {8}
    told = lambda row: [x for x in attention([row], {uid('line'): {uid('p0')}}, date(2027, 1, 12)) if x['kind'] == 'calendar_day']
    [issue] = told(policy)
    assert (issue['facts'], [f['kind'] for f in issue['fixes']]) == ({'max': 8, 'metric': 'scheduled_hours'}, ['own_line', 'acknowledge'])
    assert issue['fixes'][0]['ops'] == [{'line_id': uid('line'), 'split': True}] and not any(f['recommended'] for f in issue['fixes'])
    # A maximum of 0 is broken by any work on any day, so nothing is asked; nor of "no maximum".
    assert not told(beside({**other, 'max': 0} if 'min' in other else {'target': 0, 'max': 0}, version)) and not told(beside({**other, 'max': None}, version))
    assert found(data, beside({'min': 0, 'max': 0}, version))
    # Nothing to tell of a maximum alone, a longer period or advice.
    advice = copy.deepcopy(policy)
    advice['definition']['rule']['lines'][0]['numbers']['max']['level'] = 'high'
    assert not any(told(row) for row in (limit(8, ANY_24, version), limit(8, CALENDAR, version), beside({**other, 'max': 48}, version, 7), advice))
