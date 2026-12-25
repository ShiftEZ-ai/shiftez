"""A mandatory maximum of hours or duties counts all of a person's work also beside a minimum or a target (issue 4633).

It stays the quota it is and keeps its own count: this department's duties, from midnight to midnight. On top it counts what the same
maximum counts alone: any N x 24 real hours, and work in other departments or recorded outside the rota. The larger count holds, so no
answer gets milder. The judges below read the duties by hand and use nothing of the engine."""
import copy
from datetime import date, timedelta
from random import Random

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain import quotas
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as greedy
from packages.domain.time import aware
from packages.domain.validation import evaluate
from tests.rota_strategies import DEPARTMENT, instant, snapshot, uid, with_places

pytestmark = pytest.mark.unit

ZONE, WINTER, AUTUMN, SPRING = 'Europe/London', '2027-01-11', '2026-10-22', '2027-03-25'  # the clocks change on the third night of the last two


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
BESIDE = pytest.mark.parametrize('beside', [{'min': 0}, {'target': 1}], ids=['a minimum', 'a target'])
MEASURES = pytest.mark.parametrize('measure', ['scheduled_hours', 'duties'])


def most(data, measure, days, extra=()):
    """The judge: the most hours, or duties begun, in any N x 24 real hours."""
    spans, wide = [*duty_spans(data), *extra], timedelta(hours=24 * days)
    if measure == 'duties':
        return max((sum(at <= a < at + wide for a, _ in spans) for at, _ in spans), default=0)
    starts = [a for a, _ in spans] + [b - wide for _, b in spans]
    return max((sum((max(timedelta(0), min(b, at + wide) - max(a, at)) for a, b in spans), timedelta(0)) for at in starts), default=timedelta(0)) / timedelta(hours=1)


def maximum(value, days=7, beside=None, measure='scheduled_hours', first=WINTER, week=False, level='mandatory'):
    """One line with this maximum beside a minimum or a target: any `days` days, one day, or a calendar week."""
    numbers = {**(beside or {'min': 0}), 'max': value}
    dates = {'starts_on': str(date.fromisoformat(first) - timedelta(days=60)), 'ends_on': str(date.fromisoformat(first) + timedelta(days=120))}
    line = {'id': uid('line'), 'measure': measure, 'period': {'kind': 'calendar_week', **dates} if week else {'kind': 'rolling', 'days': days, **dates},
            'numbers': {key: {'value': number, 'level': 'medium' if key == 'target' else level} for key, number in numbers.items()}}
    definition = PolicyDefinition.model_validate({'rule': {'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2, 'lines': [line]}}).model_dump(mode='json')
    return {'id': uid('limit'), 'name': 'Hours', 'kind': 'catalogue', 'department_id': DEPARTMENT, 'status': 'active', 'active': True,
            'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': definition}


def known(data, first=WINTER):
    start = date.fromisoformat(first)
    data['workspace']['ends_on'] = str(start + timedelta(days=30))
    data['quota_context'] = {'start': instant(start - timedelta(days=70), '00:00', ZONE).isoformat(), 'end': instant(start + timedelta(days=130), '00:00', ZONE).isoformat(), 'complete': True}
    return data


def work_elsewhere(data, day, start, end, how, first=WINTER):
    """One more duty that this rota does not show: recorded outside the rota, or in another department."""
    on = date.fromisoformat(first) + timedelta(days=day)
    a, b = instant(on, start, ZONE).isoformat(), instant(on + timedelta(days=int(end <= start)), end, ZONE).isoformat()
    if how == 'recorded':
        data.setdefault('availability', []).append({'id': uid(f'away-{day}'), 'person_id': uid('p0'), 'kind': 'external_commitment', 'start': a, 'end': b})
        return
    kind = uid('type elsewhere')
    data['types'][kind] = {**copy.deepcopy(next(iter(data['types'].values()))), 'id': kind, 'department_id': uid('other department')}
    shift = copy.deepcopy(data['shifts'][0])
    shift.update(id=uid(f'away-{day}'), assignment_type_id=kind, start=a, end=b, workspace_id=uid('their rota'))
    shift['participants'] = [{**copy.deepcopy(with_places(rota(WINTER, (0, '08:00', '16:00')), {(uid('d0'), uid('p0'))})['shifts'][0]['participants'][0]),
                              'id': uid(f'away-place-{day}'), 'start': a, 'end': b}]
    data['shifts'].append(shift)


def checked(data, policy):
    return evaluate({**copy.deepcopy(data), 'policies': [copy.deepcopy(policy)]})


def said(data, policy):
    """Every error of the maximum: its count and its words."""
    return [(round(x['detail']['actual'], 3), x['detail']['display']) for x in checked(data, policy)['findings']
            if x['code'] == 'QUOTA_ABOVE_MAXIMUM' and x['severity'] == 'error']


def over(data, policy):
    return {count for count, _ in said(data, policy)}


def ends(first, last, days):
    """Work on the first day and on the last, `days` later."""
    return known(rota(WINTER, (3, *first), (3 + days, *last)))


@BESIDE
@pytest.mark.parametrize('days', [2, 7, 14])
@pytest.mark.parametrize('first,last,hours', [(('14:00', '22:00'), ('06:00', '14:00'), 16), (('12:00', '00:00'), ('00:00', '12:00'), 24)], ids=['late then early', 'noon to noon'])
def test_work_at_both_ends_of_the_period_counts_together(beside, days, first, last, hours):
    """Calendar days never see both in one period: up to 12 hours went missing. One finding says it, and from when it counts."""
    data = ends(first, last, days)
    assert most(data, 'scheduled_hours', days) == hours
    assert said(data, maximum(hours - 1, days, beside)) == [(hours, f'{hours} of {hours - 1} (counted from 14 Jan {first[0]})')]
    assert over(data, maximum(hours, days, beside)) == set()


@BESIDE
def test_duties_count_in_the_period_in_which_they_start(beside):
    data = ends(('20:00', '23:00'), ('01:00', '04:00'), 2)
    assert over(data, maximum(1, 2, beside, 'duties')) == {2}
    apart = ends(('01:00', '04:00'), ('02:00', '05:00'), 2)  # 49 hours from start to start
    assert over(apart, maximum(1, 2, beside, 'duties')) == set()


@BESIDE
@pytest.mark.parametrize('period', [{'week': True}, {'days': 7}, {'days': 1}], ids=['a calendar week', 'any 7 days', 'one day'])
@pytest.mark.parametrize('how', ['recorded', 'another department'])
@pytest.mark.parametrize('measure,here,more,words', [('scheduled_hours', 8, 4, '4 h outside this department'), ('duties', 1, 1, '1 outside this department')])
def test_work_outside_the_department_counts(beside, period, how, measure, here, more, words):
    """It is said once, with how much of it is not in this department, and not where it is."""
    data, policy = known(rota(WINTER, (1, '08:00', '16:00'))), lambda value: maximum(value, beside=beside, measure=measure, **period)
    assert over(data, policy(here)) == set()
    work_elsewhere(data, 1, '18:00', '22:00', how)
    assert over(data, policy(here + more)) == set()
    found = said(data, policy(here + more - 1))
    assert found and all(count == here + more and words in display for count, display in found)
    assert len(found) == len({display for _, display in found}) or period == {'days': 7}
    assert 'their' not in str(checked(data, policy(here + more - 1))['quota_report']['rows'])


def test_work_the_line_cannot_place_stays_out():
    """A record outside the rota has only times: a line for some weekdays leaves it out, as it does today, and refuses nothing."""
    data, policy = known(rota(WINTER, (1, '08:00', '16:00'))), maximum(8, week=True)
    work_elsewhere(data, 1, '18:00', '22:00', 'recorded')
    policy['definition']['rule']['lines'][0]['weekdays'] = [0, 1, 2, 3, 4]
    assert [x for x in checked(data, policy)['findings'] if x['rule_id'] == policy['id']] == []


def test_work_outside_the_department_alone_is_not_told_here():
    """Nobody can repair it in this rota: the period needs a counted duty of this rota."""
    data = known(rota(WINTER, (20, '08:00', '09:00')))
    for day in range(1, 5):
        work_elsewhere(data, day, '08:00', '20:00', 'another department')
    assert over(data, maximum(40, week=True)) == over(data, maximum(40, 7)) == set()


@pytest.mark.parametrize('level', ['medium', 'mandatory'])
def test_an_advice_keeps_its_count(level):
    data = known(rota(WINTER, (1, '08:00', '16:00')))
    work_elsewhere(data, 1, '18:00', '22:00', 'recorded')
    [row] = [row for row in checked(data, maximum(10, week=True, level=level))['quota_report']['rows'] if row['comparison'] == 'maximum' and row['actual']]
    assert (row['actual'], 'in_department' in row) == ((12, True) if level == 'mandatory' else (8, False))


@BESIDE
@pytest.mark.parametrize('first,hours,today', [(AUTUMN, 13, 13), (SPRING, 11, 11)])
def test_a_night_on_which_the_clocks_change_has_its_real_hours(beside, first, hours, today):
    data = known(rota(first, (2, '20:00', '08:00')), first)
    assert over(data, maximum(hours - 1, 2, beside, first=first)) == {hours} and over(data, maximum(hours, 2, beside, first=first)) == set()


def test_the_week_in_which_the_clocks_go_back_is_not_counted_milder():
    """Seven calendar days have 169 hours there, one more than 7 x 24: a duty at both ends counts in the days, not in the hours."""
    data = known(rota(AUTUMN, (0, '00:00', '08:00'), (6, '16:00', '00:00')), AUTUMN)
    assert most(data, 'scheduled_hours', 7) == 15
    assert over(data, maximum(15, 7, first=AUTUMN)) == {16}


def test_the_minimum_keeps_its_calendar_days():
    """At least 9 hours in every calendar day, over one night: 4 hours on its first day and 8 on its second."""
    data = known(rota(WINTER, (0, '20:00', '08:00')))
    short = {x['detail']['actual'] for x in checked(data, maximum(24, 1, {'min': 9}))['findings'] if x['code'] == 'QUOTA_BELOW_MINIMUM'}
    assert {4, 8} <= short and 12 not in short


def drawn(seed, days, week, measure):
    """Duties of twenty days, some of them elsewhere, with 11 hours between any two; and all their spans, for the judge."""
    rnd = Random(f'{days}:{week}:{measure}:{seed}')
    first = rnd.choice([WINTER, AUTUMN, SPRING])
    here, away, free = [], [], -99
    for day in range(20):
        start, end, a, b = rnd.choice([('08:00', '16:00', 8, 16), ('14:00', '22:00', 14, 22), ('20:00', '08:00', 20, 32)])
        if rnd.random() < .7 and day * 24 + a >= free + 11:
            (away if rnd.random() < .2 else here).append((day, start, end))
            free = day * 24 + b
            if start == '08:00' and rnd.random() < .4 and not any(d == day for d, _, _ in away):  # an evening elsewhere on the same day
                away.append((day, '17:00', '21:00'))
                free = day * 24 + 21
    data = known(rota(first, *(here or [(0, '08:00', '16:00')])), first)
    own = duty_spans(data)
    for duty in away:
        work_elsewhere(data, *duty, rnd.choice(['recorded', 'another department']), first)
    spans = [tuple(instant(date.fromisoformat(first) + timedelta(days=day + int(clock == end and end <= start)), clock, ZONE) for clock in (start, end)) for day, start, end in away]
    return data, first, own, sorted(own + spans), rnd.choice([1, 2, 4] if measure == 'duties' else [8, 16, 40])


def fullest(own, spans, first, days, week, measure):
    """The judge of a maximum alone: the most in any N x 24 real hours, or in one calendar day or week, that holds work of this rota."""
    if week or days == 1:
        midnight = lambda n: instant(date.fromisoformat(first) + timedelta(days=n), '00:00', ZONE)
        begin = [n for n in range(-14, 40) if days == 1 and not week or (date.fromisoformat(first) + timedelta(days=n)).weekday() == 0]
        periods = [(midnight(n), midnight(n + (7 if week else 1))) for n in begin]
    else:
        wide = timedelta(hours=24 * days)
        periods = [(at, at + wide) for a, b in spans for at in ({a} if measure == 'duties' else {a, b - wide})]
    held = lambda a, b, lo, hi: a <= lo < b if measure == 'duties' else lo < b and a < hi
    amount = lambda a, b: (sum(held(a, b, lo, hi) for lo, hi in spans) if measure == 'duties'
                           else sum((max(timedelta(0), min(b, hi) - max(a, lo)) for lo, hi in spans), timedelta(0)) / timedelta(hours=1))
    return max((amount(a, b) for a, b in periods if any(held(a, b, lo, hi) for lo, hi in own)), default=0)


@MEASURES
@pytest.mark.parametrize('days,week', [(7, True), (7, False), (2, False), (14, False), (1, False)], ids=['a calendar week', 'any 7 days', 'any 2 days', 'any 14 days', 'one day'])
def test_the_larger_count_holds_on_random_rotas(days, week, measure, monkeypatch):
    """No count of any row gets smaller, and the largest is the larger one of today's and the judge's."""
    raised = 0
    for seed in range(12):
        data, first, own, spans, value = drawn(seed, days, week, measure)
        policy = maximum(value, days, measure=measure, first=first, week=week)
        now = {(row['starts_on'], row['comparison']): row['actual'] for row in checked(data, policy)['quota_report']['rows']}
        found = over(data, policy)
        with monkeypatch.context() as patch:
            patch.setattr(quotas, 'as_limit', lambda policy: None)
            today = {(row['starts_on'], row['comparison']): row['actual'] for row in checked(data, policy)['quota_report']['rows']}
        assert now.keys() == today.keys() and all(now[key] >= today[key] for key in now), seed
        assert all(now[key] == today[key] for key in now if key[1] == 'minimum'), seed
        truth, before = fullest(own, spans, first, days, week, measure), max(today[key] for key in today if key[1] == 'maximum')
        assert max(now.values()) == pytest.approx(max(truth, before), abs=1e-3), (seed, truth, before)
        assert bool(found) is (max(truth, before) > value), seed
        raised += truth > before
    assert raised > 1


@ENGINES
@BESIDE
def test_no_scheduler_goes_over(engine, beside):
    nights = known(rota(WINTER, *((day, '20:00', '08:00') for day in (0, 3, 6)), placed=False))
    assert [scheduled(engine, nights, maximum(value, 2, beside))[1] for value in (8, 12)] == [0, 3]
    both = known(rota(WINTER, (3, '14:00', '22:00'), (10, '06:00', '14:00'), placed=False))
    filled, count = scheduled(engine, both, maximum(12, 7, beside))
    assert (count, most(filled, 'scheduled_hours', 7)) == (1, 8)


@ENGINES
@pytest.mark.parametrize('how', ['recorded', 'another department'])
def test_no_scheduler_fills_a_week_that_is_full_elsewhere(engine, how):
    """At most 48 hours, 10 of them elsewhere: 38 are left, which is four duties of eight hours."""
    data = known(rota(WINTER, *((day, '08:00', '16:00') for day in range(5)), placed=False))
    work_elsewhere(data, 5, '08:00', '18:00', how)
    assert scheduled(engine, data, maximum(48, week=True))[1] == 4


@ENGINES
def test_a_week_that_is_over_through_work_elsewhere_alone_stops_no_run(engine):
    """Nothing is added, and the model still has an answer."""
    data = known(rota(WINTER, *((day, '08:00', '16:00') for day in range(2)), placed=False))
    for day in range(2, 6):
        work_elsewhere(data, day, '08:00', '20:00', 'recorded')
    assert scheduled(engine, data, maximum(40, week=True))[1] == 0


def older(value, days=7, week=False, first=WINTER, **settings):
    """The same maximum as an older rule of its own, stored as a quota."""
    start = date.fromisoformat(first)
    rule = {'kind': 'block_quota', 'starts_on': str(start - timedelta(days=60)), 'ends_on': str(start + timedelta(days=120)), 'metric': 'scheduled_hours',
            'comparison': 'maximum', 'amount': value, **({'window_alignment': 'calendar_week'} if week else {'window_days': days}), **settings}
    exception = {'exception_allowed': True} if settings.get('repeat') is None and week else {}
    definition = PolicyDefinition.model_validate({'rule': rule, 'severity': 'mandatory', **exception}).model_dump(mode='json')
    return {'id': uid('limit'), 'name': 'Hours', 'kind': 'block_quota', 'department_id': DEPARTMENT, 'status': 'active', 'active': True,
            'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': definition}


@pytest.mark.parametrize('period', [{'week': True}, {'days': 7}, {'days': 1}], ids=['a calendar week', 'any 7 days', 'one day'])
def test_a_maximum_that_leaves_overtime_out_still_does(period):
    data = known(rota(WINTER, (1, '08:00', '16:00')))
    work_elsewhere(data, 1, '18:00', '22:00', 'another department')
    assert over(data, older(11, **period)) == over(data, older(11, overtime='exclude', **period)) == {12}
    data['shifts'][-1]['participants'][0]['overtime'] = True
    assert over(data, older(11, **period)) == {12} and over(data, older(8, overtime='exclude', **period)) == set()


@pytest.mark.parametrize('settings', [{'overtime': 'only'}, {'assignment_type_ids': [uid('type day')]}, {'participation': ['staff']},
                                      {'window_alignment': 'fixed', 'prorate_partial_windows': True}, {'window_days': 32}, {'window_alignment': 'fixed'}], ids=lambda x: ' '.join(x))
def test_a_maximum_only_a_quota_can_count_keeps_its_count(settings):
    assert quotas.as_limit(older(10, **settings)) is None


def test_an_approved_exception_covers_the_larger_count_too():
    data, policy = known(rota(WINTER, (1, '08:00', '16:00'))), older(10, week=True)
    work_elsewhere(data, 1, '18:00', '22:00', 'recorded')
    assert over(data, policy) == {12}
    data['exceptions'] = [{'id': uid('exception'), 'status': 'approved', 'policy_id': policy['id'], 'policy_revision': 1, 'person_id': uid('p0'),
                           'starts_on': WINTER, 'ends_on': str(date.fromisoformat(WINTER) + timedelta(days=7))}]
    assert over(data, policy) == set()


def test_a_typed_reason_counts_only_when_the_rest_is_within_the_limit():
    """Two duties here and one elsewhere. Without the duty that has a reason, what is left may be over still."""
    data = known(rota(WINTER, (1, '08:00', '16:00'), (2, '08:00', '16:00')))
    work_elsewhere(data, 3, '08:00', '18:00', 'recorded')
    data['shifts'][0]['participants'][0]['override_reason'] = 'Agreed with the person'
    assert over(data, older(17, week=True)) == {26}, '18 hours are left, one too many'
    assert over(data, older(18, week=True)) == set()


@pytest.mark.parametrize('days', [2, 7])
def test_the_short_check_of_one_choice_finds_what_the_whole_check_finds(days):
    """Fill options and swaps read only the periods near the duty: also one that ends on the morning after its last day."""
    data, policy = ends(('14:00', '22:00'), ('06:00', '14:00'), days), maximum(15, days)
    day = str(date.fromisoformat(WINTER) + timedelta(days=3 + days))
    near = {**copy.deepcopy(data), 'policies': [copy.deepcopy(policy)], 'quota_subjects': {uid('p0')}, 'quota_dates': (day, day)}
    found = [x['detail']['actual'] for x in evaluate(near, quota_only=True, explain_findings=False)['findings'] if x['code'] == 'QUOTA_ABOVE_MAXIMUM']
    assert set(found) == over(data, policy) == {16}


def test_the_finding_and_its_cause_say_where_the_hours_come_from():
    data, policy = known(rota(WINTER, (1, '08:00', '16:00'))), maximum(10, week=True)
    work_elsewhere(data, 1, '18:00', '22:00', 'another department')
    [finding] = [x for x in checked(data, policy)['findings'] if x['code'] == 'QUOTA_ABOVE_MAXIMUM']
    assert finding['cause']['count_note'] == finding['detail']['count_note'] == '4 h outside this department'
    assert finding['detail']['affected_shift_ids'] == [data['shifts'][0]['id']] and finding['shift_id'] == data['shifts'][0]['id']


@pytest.mark.parametrize('level', [None, 'mandatory'])
def test_a_line_without_its_own_strength_counts_like_the_line_above_it(level):
    """The person's own 10 hours, blank or a must, under everyone's must: one finding of 12 hours."""
    data, policy = known(rota(WINTER, (1, '08:00', '16:00'))), maximum(40, week=True)
    work_elsewhere(data, 1, '18:00', '22:00', 'recorded')
    lines = policy['definition']['rule']['lines']
    own = copy.deepcopy(lines[0])
    own.update(id=uid('own'), who={'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [uid('p0')]}]})
    own['numbers']['max'].update(value=10, level=level)
    lines.append(own)
    assert over(data, policy) == {12}
