"""A mandatory limit, and a rule that replaces it for a clinic, a place, a duty type, weekdays or dates (#4930).

The general limit counts all the work of a period or of a run of days, unless every hour there is one of the other rule's
and that one is looser. A stricter one stands beside it and counts the duties it names (weeks: test_clinic_numbers.py)."""
import copy
from datetime import date, datetime, time, timezone

import pytest

from apps.api.services import person_workload, staffing
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as basic
from packages.domain.rule_map import reach
from packages.domain.validation import EvaluationSnapshot, evaluate, index_person_rows
from tests.rota_strategies import CLINIC, RANK, participant, policy, snapshot, uid

ELSEWHERE, OTHER_PLACE, OTHER_RANK = uid('clinic-b'), uid('room-b'), uid('rank-b')
SPAN = {'starts_on': '2027-06-01', 'ends_on': '2027-08-01', 'comparison': 'maximum'}
PERIODS = {
    'hours a month': ({'metric': 'scheduled_hours', 'window_alignment': 'calendar_month'}, 40),
    'reserved hours a month': ({'metric': 'reserved_hours', 'window_alignment': 'calendar_month'}, 40),
    'duties a month': ({'metric': 'duties', 'window_alignment': 'calendar_month'}, 5),
    'weekends a month': ({'metric': 'weekends', 'window_alignment': 'calendar_month'}, 1),
    'hours a week': ({'metric': 'scheduled_hours', 'window_alignment': 'calendar_week'}, 40),
    'hours in any 7 days': ({'metric': 'scheduled_hours', 'window_days': 7}, 40),
    'hours in 14 days': ({'metric': 'scheduled_hours', 'window_alignment': 'fixed', 'window_days': 14, 'window_anchor_on': '2027-06-14'}, 40),
    'hours in the whole period': ({'metric': 'scheduled_hours'}, 40),
}


def one_of(field, *values):
    return {'field': field, 'op': 'any', 'values': list(values)}


def all_of(*conditions):
    return {'conditions': {'match': 'all', 'conditions': list(conditions)}}


DUTIES = {'a clinic': all_of(one_of('service_ids', CLINIC)), 'a place': all_of(one_of('location_ids', OTHER_PLACE)),
          'a duty type': all_of(one_of('assignment_type_ids', uid('night'))), 'weekdays': {'weekdays': [5, 6]}}
PEOPLE = {'a rank': one_of('category_ids', RANK), 'a person': one_of('person_ids', uid('p0')), 'a tag': one_of('tags', 'synthetic')}


def limits(period, own, scope, severity='mandatory', replaces=True, **more):
    rule, amount = PERIODS[period]
    general = policy('general', {'kind': 'block_quota', **SPAN, **rule, 'amount': amount, **more}, severity=severity)
    return [general, policy('own', {'kind': 'block_quota', **SPAN, **rule, 'amount': own, **more}, scope, severity,
                            **({'overrides': [general['id']]} if replaces else {}))]


def rota(duties, policies, placed=True):
    """Two people: p0 has the rank, the tag and the duties (day, type, clinic), p1 has another rank."""
    data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 2, 'duties': [[day, kind] for day, kind, _ in duties],
                     'rules': [], 'leave': [], 'cover': {'day': [0, None], 'night': [0, None]},
                     'placed': [[n, 0] for n in range(len(duties))] if placed else []})
    data['workspace']['ends_on'] = '2027-06-28'
    data['quota_context'] = {'complete': True, 'start': '2027-06-01T00:00:00+00:00', 'end': '2027-08-01T00:00:00+00:00', 'publications': []}
    data['services'][ELSEWHERE] = {**data['services'][CLINIC], 'id': ELSEWHERE, 'name': 'Other synthetic clinic'}
    data['locations'][OTHER_PLACE] = {**next(iter(data['locations'].values())), 'id': OTHER_PLACE, 'name': 'Other synthetic room'}
    data['categories'][OTHER_RANK] = {**data['categories'][RANK], 'id': OTHER_RANK}
    data['people'][uid('p0')]['tags'] = ['synthetic']
    data['memberships'][1]['category_id'] = OTHER_RANK
    data['eligibilities'] = [{**row, 'id': uid(row['id'] + clinic), 'service_id': clinic} for row in data['eligibilities']
                             for clinic in (CLINIC, ELSEWHERE) if row['person_id'] == uid('p0')]
    for shift, (_, _, clinic) in zip(data['shifts'], duties, strict=True):
        shift['service_ids'] = [CLINIC if clinic == 'own' else ELSEWHERE]
    for kind in (*data['types'].values(), *(shift['type_snapshot'] for shift in data['shifts'])):
        kind['definition']['requirements'][0]['target'] = 1
    data['policies'] = policies
    return data


def reported(data):
    """Which of the two limits a finding names, with the number found and its weight."""
    return [(row['message'], row['detail']['actual'], row['severity']) for row in evaluate(data)['findings']
            if row['code'] == 'QUOTA_ABOVE_MAXIMUM' and row['rule_id'] in {uid('general'), uid('own')}]


def placed(data):
    counts = [len(engine(data, 6, deterministic=True)['additions']) for engine in (basic, cp_sat)]
    assert counts[0] == counts[1]
    return counts[0]


def six(clinic='elsewhere', kind='day'):
    return [(day, kind, clinic) for day in range(6)] if kind == 'day' else [(2 * day, kind, clinic) for day in range(6)]


@pytest.mark.parametrize('period', PERIODS)
def test_the_general_limit_holds_for_somebody_who_never_works_at_the_clinic(period):
    weekends = period.startswith('weekends')
    duties = [(4, 'day', 'elsewhere'), (11, 'day', 'elsewhere')] if weekends else six()
    amount = PERIODS[period][1]
    limit = limits(period, amount + 1 if amount < 10 else amount + 8, DUTIES['a clinic'])
    found = reported(rota(duties, limit))
    assert found and {(name, weight) for name, _, weight in found} == {('general', 'error')}
    assert found == reported(rota(duties, limit[:1])), 'the same answer as without the other rule'
    assert placed(rota(duties, limit, placed=False)) == len(duties) - 1


@pytest.mark.parametrize('names', DUTIES)
def test_whatever_part_of_the_work_the_other_rule_names(names):
    limit = limits('hours a month', 48, DUTIES[names])
    duties = [(day, 'day', 'elsewhere') for day in (0, 1, 2, 3, 7, 8)]  # no Saturday or Sunday, no night, in the usual room
    assert reported(rota(duties, limit)) == [('general', 48.0, 'error')]
    assert placed(rota(duties, limit, placed=False)) == 5


def test_an_advice_comes_back_too():
    limit = limits('hours a month', 48, DUTIES['a clinic'], 'advisory')
    assert reported(rota(six(), limit)) == [('general', 48.0, 'warning')]


@pytest.mark.parametrize('own,expected,count', [(48, [], 6), (56, [], 6), (30, [('general', 48.0, 'error'), ('own', 48.0, 'error')], 3)])
def test_work_at_the_clinic_follows_the_clinics_number(own, expected, count):
    limit = limits('hours a month', own, DUTIES['a clinic'])
    assert sorted(reported(rota(six('own'), limit))) == expected
    assert placed(rota(six('own'), limit, placed=False)) == count


WORK = {'a clinic': (six('own'), six()), 'a duty type': (six(kind='night'), six()),
        'weekdays': ([(day, 'day', 'elsewhere') for day in (5, 6, 12, 13)], [(day, 'day', 'elsewhere') for day in (0, 1, 2, 3, 7, 8)])}


@pytest.mark.parametrize('names', WORK)
@pytest.mark.parametrize('who', PEOPLE)
def test_a_rule_that_names_people_and_a_part_of_their_work(who, names):
    """All their work has the general number, the named part a stricter one of its own."""
    scope = {**all_of(PEOPLE[who], *DUTIES[names].get('conditions', {}).get('conditions', ())),
             **{key: value for key, value in DUTIES[names].items() if key == 'weekdays'}}
    inside, outside = WORK[names]
    limit = limits('hours a month', 24, scope)
    worked = sum(8 if kind == 'day' else 12 for _, kind, _ in inside)
    over = [('general', float(worked), 'error')] if worked > 40 else []
    assert sorted(reported(rota(inside, limit))) == [*over, ('own', float(worked), 'error')]
    assert reported(rota(outside, limit)) == [('general', 48.0, 'error')]
    assert placed(rota(outside, limit, placed=False)) == 5


@pytest.mark.parametrize('who', PEOPLE)
def test_a_rule_that_names_only_people_replaces_the_limit_for_all_their_work(who):
    assert reported(rota(six(), limits('hours a month', 48, all_of(PEOPLE[who])))) == []
    assert reported(rota(six(), limits('hours a month', 30, all_of(PEOPLE[who])))) == [('own', 48.0, 'error')]
    assert placed(rota(six(), limits('hours a month', 48, all_of(PEOPLE[who])), placed=False)) == 6


@pytest.mark.parametrize('who', [one_of('category_ids', OTHER_RANK), one_of('person_ids', uid('p1'))], ids=['another rank', 'another person'])
def test_a_rule_for_other_people_leaves_the_limit(who):
    for scope in (all_of(who), all_of(who, one_of('service_ids', CLINIC))):
        assert reported(rota(six(), limits('hours a month', 48, scope))) == [('general', 48.0, 'error')]


@pytest.mark.parametrize('basis', ['department_days', 'countable_session_days', 'eligible_duty_days'])
def test_a_limit_shared_out_over_the_period_has_the_share_it_has_without_the_other_rule(basis):
    share = {'proration_bounds': 'both', 'proration_basis': basis, 'rounding': 'down'}
    found = [reported(rota(six(), limits('hours a month', 48, DUTIES['a clinic'], replaces=replaces, **share))) for replaces in (True, False)]
    assert found[0] == found[1] and found[0][0][0] == 'general'


@pytest.mark.parametrize('starts_on,ends_on', [('2027-06-21', None), ('2020-01-01', '2027-06-21')])
def test_a_rule_that_begins_or_ends_inside_the_period_changes_nothing(starts_on, ends_on):
    limit = limits('hours a month', 48, DUTIES['a clinic'])
    limit[1].update(starts_on=starts_on, ends_on=ends_on)
    assert reported(rota(six(), limit)) == [('general', 48.0, 'error')]


KINDS = {  # the rule, its number for everyone, a looser one and a stricter one
    'hours a week': ({'kind': 'max_hours', 'window': 'week'}, 'hours', 40, 48, 24),
    'hours in any 7 days': ({'kind': 'max_hours', 'window': 'rolling', 'window_days': 7}, 'hours', 40, 48, 24),
    'duties a week': ({'kind': 'max_duties', 'window': 'week'}, 'maximum', 5, 6, 3),
    'days in a row': ({'kind': 'max_consecutive_days'}, 'maximum', 5, 6, 3),
    'weekends in a row': ({'kind': 'max_consecutive_weekends'}, 'maximum', 1, 2, None),
    'hours a month': ({'kind': 'block_quota', **SPAN, **PERIODS['hours a month'][0]}, 'amount', 40, 48, 24),
    'duties a month': ({'kind': 'block_quota', **SPAN, **PERIODS['duties a month'][0]}, 'amount', 5, 6, 3),
}
CODES = {'MAX_HOURS', 'MAX_DUTIES', 'CONSECUTIVE_DAYS', 'CONSECUTIVE_WEEKENDS', 'QUOTA_ABOVE_MAXIMUM'}
WEEKLY = {  # two ways to write one weekly limit
    'hours': [({'kind': 'max_hours', 'window': 'week'}, 'hours'),
              ({'kind': 'block_quota', **SPAN, 'metric': 'scheduled_hours', 'window_alignment': 'calendar_week'}, 'amount')],
    'duties': [({'kind': 'max_duties', 'window': 'week'}, 'maximum'),
               ({'kind': 'block_quota', **SPAN, 'metric': 'duties', 'window_alignment': 'calendar_week'}, 'amount')]}


def written(rule, field, general, own, scope=None, **dates):
    limit = [policy('general', {**rule, field: general}), policy('own', {**rule, field: own}, scope, overrides=[uid('general')])]
    limit[1].update(dates)
    return limit


def pair(kind, own, scope):
    rule, field, amount, _, _ = KINDS[kind]
    return written(rule, field, amount, own, scope)


def broken(data):
    """The names of the limits that errors cite, with the first day of the period or run."""
    return {(row['message'], row['start'][:10]) for row in evaluate(data)['findings'] if row['severity'] == 'error' and row['code'] in CODES}


def cited(data):
    return {name for name, _ in broken(data)}


def mixed(kind, first='own', last='elsewhere'):
    """Half the work at the clinic of the replacing rule, half elsewhere: more than the general number only together."""
    if kind == 'weekends in a row':
        return [(5, 'day', first), (12, 'day', last)]
    return [(day, 'day', first if day < 3 else last) for day in range(6)]


@pytest.mark.parametrize('kind', KINDS)
def test_everyone_else_keeps_that_rule(kind):
    """The words beside a rule that replaces a mandatory limit are true for every kind of limit it can replace."""
    duties, limit = mixed(kind, 'elsewhere'), pair(kind, KINDS[kind][3], DUTIES['a clinic'])
    assert cited(rota(duties, limit)) == {'general'}
    assert placed(rota(duties, limit, placed=False)) == len(duties) - 1


@pytest.mark.parametrize('kind', KINDS)
def test_work_under_both_limits_counts_together_against_the_looser_one(kind):
    duties, limit = mixed(kind), pair(kind, KINDS[kind][3], DUTIES['a clinic'])
    assert cited(rota(duties, limit)) == {'general'}
    assert placed(rota(duties, limit, placed=False)) == len(duties) - 1


@pytest.mark.parametrize('kind', [kind for kind in KINDS if KINDS[kind][4]])
def test_a_stricter_number_counts_its_own_work_and_the_general_one_all(kind):
    """Three days elsewhere and three at the clinic, which allows three."""
    duties, limit = mixed(kind, 'elsewhere', 'own'), pair(kind, KINDS[kind][4], DUTIES['a clinic'])
    assert cited(rota(duties, limit)) == {'general'}
    assert placed(rota(duties, limit, placed=False)) == 5
    more = [*duties[:2], *((day, 'day', 'own') for day in range(2, 6))]
    assert cited(rota(more, limit)) == {'general', 'own'}


@pytest.mark.parametrize('who', PEOPLE)
@pytest.mark.parametrize('kind', KINDS)
def test_a_rule_that_names_only_people_has_all_their_work(kind, who):
    duties, limit = mixed(kind), pair(kind, KINDS[kind][3], all_of(PEOPLE[who]))
    assert cited(rota(duties, limit)) == set()
    assert placed(rota(duties, limit, placed=False)) == len(duties)


@pytest.mark.parametrize('names', DUTIES)
@pytest.mark.parametrize('kind', ['hours a week', 'duties a week', 'days in a row'])
def test_work_outside_the_rota_is_the_general_limits_own(kind, names):
    """An external commitment names no clinic, place or duty type. Its day is known: it is no Saturday."""
    inside = {'a clinic': (5, 'day', 'own'), 'a place': (5, 'day', 'own'), 'a duty type': (5, 'night', 'elsewhere'), 'weekdays': (5, 'day', 'elsewhere')}[names]
    limit = pair(kind, KINDS[kind][3] + (12 if 'hours' in kind else 1), DUTIES[names])

    def case(days, put=True):
        data = rota([inside], limit, placed=put)
        for shift in data['shifts']:
            shift['location_id'] = OTHER_PLACE if names == 'a place' else shift['location_id']
        data['availability'] = [{'id': uid(f'outside-{day}'), 'person_id': uid('p0'), 'kind': 'external_commitment', 'status': 'active',
                                 'start': f'2027-06-{14 + day}T09:00:00+00:00', 'end': f'2027-06-{14 + day}T17:00:00+00:00'} for day in days]
        return data

    last_day = kind == 'days in a row'  # the run ends with the named work: its own number holds on that day
    assert cited(case(range(5))) == (set() if last_day else {'general'})
    assert placed(case(range(5), put=False)) == (1 if last_day else 0)
    fewer = range(3 if names == 'a duty type' else 4)  # a night has twelve hours
    assert cited(case(fewer)) == set() and placed(case(fewer, put=False)) == 1


FIRST_WEEK, SECOND_WEEK = '2027-06-14', '2027-06-21'


@pytest.mark.parametrize('rule,field', WEEKLY['hours'], ids=['a week', 'a calendar week'])
@pytest.mark.parametrize('dates,duties,found,count', [
    # Everyone 40 h a week, 60 until Sunday. A night from Sunday into Monday: 44 h of the raised week, all of them under 60.
    ({'starts_on': FIRST_WEEK, 'ends_on': SECOND_WEEK}, [*range(5), (6, 'night')], set(), 6),
    # Its eight hours after midnight and five more days are 48 h of the next week, under 40 again.
    ({'starts_on': FIRST_WEEK, 'ends_on': SECOND_WEEK}, [(6, 'night'), *range(8, 13)], {('general', SECOND_WEEK)}, 5),
    # 60 from Monday: the evening before is still under 40 ...
    ({'starts_on': SECOND_WEEK}, [*range(5), (6, 'night')], {('general', FIRST_WEEK)}, 5),
    # ... and the hours after midnight are under 60 already.
    ({'starts_on': SECOND_WEEK}, [(6, 'night'), *range(8, 13)], set(), 6),
], ids=['raised until Sunday', 'the week after it', 'the week before it', 'raised from Monday'])
def test_a_night_over_the_border_of_a_raised_week(rule, field, dates, duties, found, count):
    duties = [(*(day if isinstance(day, tuple) else (day, 'day')), 'elsewhere') for day in duties]
    limit = written(rule, field, 40, 60, **dates)
    assert broken(rota(duties, limit)) == found
    assert placed(rota(duties, limit, placed=False)) == count


@pytest.mark.parametrize('rule,field', WEEKLY['duties'], ids=['a week', 'a calendar week'])
@pytest.mark.parametrize('ends_on,days,found,count', [
    ('2027-06-17', [0, 1, 2], set(), 3),  # until Wednesday: its last night is Thursday's too, the only one of the two for everyone
    (SECOND_WEEK, [4, 5, 6], set(), 3),  # until Sunday: its hours in the old week are all replaced
], ids=['inside a week', 'at the end of a week'])
def test_the_last_night_of_a_looser_number_of_duties(rule, field, ends_on, days, found, count):
    duties = [(day, 'night' if day == days[-1] else 'day', 'elsewhere') for day in days]
    limit = written(rule, field, 2, 4, all_of(PEOPLE['a rank']), ends_on=ends_on)
    assert broken(rota(duties, limit)) == found
    assert placed(rota(duties, limit, placed=False)) == count


@pytest.mark.parametrize('scope', [None, PEOPLE['a rank']], ids=['dates', 'a rank'])
@pytest.mark.parametrize('rule,field', WEEKLY['duties'], ids=['a week', 'a calendar week'])
def test_the_night_into_a_looser_number_of_duties_counts_for_the_number_it_begins_under(rule, field, scope):
    """Two duties for everyone, four from Thursday: Monday, Tuesday and the night from Wednesday are three of two."""
    duties = [(0, 'day', 'elsewhere'), (1, 'day', 'elsewhere'), (2, 'night', 'elsewhere')]
    limit = written(rule, field, 2, 4, scope and all_of(scope), starts_on='2027-06-17')
    assert broken(rota(duties, limit)) == {('general', FIRST_WEEK)}
    assert placed(rota(duties, limit, placed=False)) == 2


@pytest.mark.parametrize('second', ['day', 'night'])
@pytest.mark.parametrize('rule,field', WEEKLY['duties'], ids=['a week', 'a calendar week'])
def test_wednesday_and_thursday_night_before_a_looser_number_from_friday(rule, field, second):
    """Everyone one duty a week, a rank five from Friday on: a night from Thursday into Friday is the second duty for everyone's one."""
    limit = written(rule, field, 1, 5, all_of(PEOPLE['a rank']), starts_on='2027-06-18')
    duties = [(2, 'day', 'elsewhere'), (3, second, 'elsewhere')]
    data = rota(duties, limit)
    assert broken(data) == {('general', FIRST_WEEK)}
    assert {row['detail']['actual'] for row in evaluate(data)['findings'] if row['code'] in CODES} == {2}
    assert placed(rota(duties, limit, placed=False)) == 1


@pytest.mark.parametrize('rule,field', WEEKLY['hours'], ids=['a week', 'a calendar week'])
def test_the_last_night_of_a_dated_rule_that_has_its_own_number_for_nights(rule, field):
    """Until Tuesday a rule has a number for days and another one for nights. After the last midnight neither is in force, and
    everyone's number holds: for the twelve hours of that night, not for the day before it."""
    nights = {**policy('nights', {**rule, field: 60}, DUTIES['a duty type'], overrides=[uid('own')]), 'starts_on': '2027-06-16', 'ends_on': '2027-06-23'}
    duties = [(7, 'day', 'elsewhere'), (8, 'night', 'elsewhere')]
    found = [cited(rota(duties, [*written(rule, field, amount, 60, starts_on='2027-06-16', ends_on='2027-06-23'), nights])) for amount in (11, 12)]
    assert found == [{'general'}, set()]


def changed(data, duties, long=(), other_department=()):
    """Some duties (by number) run 07:00-20:00; some belong to a published rota of another department, at none of these clinics."""
    away = uid('other-department')
    for n in long:
        for row in (data['shifts'][n], *data['shifts'][n]['participants']):
            row.update(start=row['start'].replace('T08', 'T07'), end=row['end'].replace('T16', 'T20'))
    for n in other_department:
        shift, kind = data['shifts'][n], uid('elsewhere')
        data['departments'][away] = {'id': away, 'name': 'Other synthetic department'}
        data['types'][kind] = {**data['types'][shift['assignment_type_id']], 'id': kind, 'department_id': away}
        shift.update(workspace_id=uid('published'), assignment_type_id=kind, service_ids=[uid('clinic-z')])
        shift['type_snapshot'] = {**shift['type_snapshot'], 'id': kind}
        shift['participants'] = shift['participants'] or [participant(shift['id'], uid('p0'), shift['start'], shift['end'])]
        data['focus_ids'].remove(shift['id'])
    assert len(data['shifts']) == len(duties)
    return data


@pytest.mark.parametrize('kind,duties,count', [
    ('hours a week', [(day, 'day', 'own') for day in range(5)], 4),
    ('duties a week', [(day, 'day', 'own') for day in range(5)], 4),
    ('days in a row', [(day, 'day', 'elsewhere') for day in range(5)], 4),
    ('weekends in a row', [(5, 'day', 'elsewhere')], 0),
])
def test_work_in_another_department_is_the_general_limits_own(kind, duties, count):
    """No clinic's rule names it. The last duty is there; the others are at the clinic of the replacing rule or at another one."""
    duties = [*duties, (duties[-1][0] + (7 if 'weekends' in kind else 1), 'day', 'elsewhere')]
    limit, last = pair(kind, 90 if 'hours' in kind else 4 if 'weekends' in kind else 9, DUTIES['a clinic']), [len(duties) - 1]
    assert cited(changed(rota(duties, limit), duties, other_department=last)) == {'general'}
    assert placed(changed(rota(duties, limit, placed=False), duties, other_department=last)) == count


NIGHTS = {'start_time': '20:00', 'end_time': '08:00'}


@pytest.mark.parametrize('kind', KINDS)
def test_a_rule_for_a_time_of_day_takes_no_duty_that_is_mostly_outside_it(kind):
    """07:00 to 20:00 begins inside 20:00 to 08:00. Twelve of its thirteen hours are the general limit's own."""
    duties = mixed(kind, 'elsewhere')
    limit = pair(kind, 90 if 'hours' in kind else 4 if 'weekends' in kind else 9, NIGHTS)
    assert cited(changed(rota(duties, limit), duties, long=range(len(duties)))) == {'general'}


@pytest.mark.parametrize('clock,found', [(NIGHTS, set()), ({'start_time': '20:00', 'end_time': '07:30'}, {'general'})], ids=['whole nights', 'half an hour less'])
def test_a_night_that_leaves_the_named_time_counts_for_both(clock, found):
    """48 hours of nights: under 60 of their own, over everyone's 40."""
    duties = [(day, 'night', 'elsewhere') for day in (0, 1, 2, 3)]
    assert cited(rota(duties, pair('hours a week', 60, clock))) == found
    assert cited(rota(duties, pair('hours a week', 36, clock))) == {'general', 'own'}


MONDAY, SATURDAY, SUNDAY = {'weekdays': [0]}, 5, 6


@pytest.mark.parametrize('duties,number,found', [
    ([(5, 'day'), (6, 'day'), (7, 'night')], 9, {'general'}),  # the hours after midnight are Tuesday's
    ([(4, 'day'), (5, 'day'), (6, 'night')], 4, {'general'}),  # the hours before midnight are Sunday's
    ([(4, 'day'), (5, 'day'), (6, 'night')], 5, {'general'}),
    ([(4, 'day'), (5, 'day'), (6, 'day'), (7, 'day')], 5, set()),  # only work inside Monday on the last day: the general one gives way
    ([(3, 'day'), (4, 'day'), (5, 'day'), (6, 'day'), (7, 'day')], 4, {'general', 'own'}),
    ([(4, 'day'), (5, 'day'), (6, 'day'), (7, 'day')], 3, {'general'}),  # the same number: one Monday is no run of four
], ids=['into Tuesday', 'from Sunday, 4', 'from Sunday, 5', 'inside Monday', 'four days before Monday', 'inside Monday, 3'])
def test_days_in_a_row_up_to_a_monday_with_its_own_number(duties, number, found):
    """Everyone three days in a row. A duty on the last day is taken whole: with hours on both sides of a midnight it counts for both."""
    limit = written(KINDS['days in a row'][0], 'maximum', 3, number, MONDAY)
    duties = [(*duty, 'elsewhere') for duty in duties]
    assert cited(rota(duties, limit)) == found
    placed(rota(duties, limit, placed=False))  # both schedulers place the same number


@pytest.mark.parametrize('rule,field', WEEKLY['hours'], ids=['a week', 'a calendar week'])
def test_a_strict_rule_for_mondays_counts_mondays(rule, field):
    """8 h on Mondays, 48 h in all. It reads a duty by its start, like a rule for Mondays that replaces nothing."""
    limit = written(rule, field, 48, 8, MONDAY)
    first = [(day, 'day', 'elsewhere') for day in (1, 2, 3, 4)] + [(6, 'night', 'elsewhere')]
    assert broken(rota([*first, *((day, 'day', 'elsewhere') for day in (8, 9, 10))], limit)) == set()
    assert broken(rota([*first, (7, 'night', 'elsewhere')], limit)) == {('own', SECOND_WEEK)}


@pytest.mark.parametrize('kind', KINDS)
def test_an_advice_never_takes_a_mandatory_limit_away(kind):
    """An older stored rule can still name one; a new one is refused."""
    limit = pair(kind, KINDS[kind][3], DUTIES['a clinic'])
    limit[1]['definition']['severity'] = 'advisory'
    duties = mixed(kind, 'own', 'own')
    assert cited(rota(duties, limit)) == {'general'}
    assert placed(rota(duties, limit, placed=False)) == len(duties) - 1


def test_a_weekend_rule_has_no_hours_after_the_weekend():
    """Weekends a month: the general limit's own hours count for it only when they are on a weekend."""
    rule = {'kind': 'block_quota', **SPAN, **PERIODS['weekends a month'][0]}
    limit = written(rule, 'amount', 1, 3, DUTIES['a clinic'])
    duties = [(5, 'day', 'own'), (12, 'day', 'own'), (8, 'day', 'elsewhere')]
    assert cited(rota(duties, limit)) == set()
    assert cited(rota([*duties[:1], (12, 'day', 'elsewhere')], limit)) == {'general'}


# Work that stays whatever a run decides: mornings that are filled, and an afternoon that is still open.

STAYS = ('locked here', 'another department', 'outside commitment')
DAYS_IN_A_ROW, SATURDAYS_IN_A_ROW = [0, 1, 2, 3], [5, 12, 19]
KEPT = {'days': ('days in a row', 2, 3, 5, DAYS_IN_A_ROW), 'weekends': ('weekends in a row', 1, 2, 4, SATURDAYS_IN_A_ROW)}


MORNINGS = {'start_time': '08:00', 'end_time': '12:00'}


def two_looser(rule, field, general, own, kept, scope=MORNINGS):
    """Everyone's number, a looser one at the clinic and a still looser one for the kept work: with both, the lower of the two
    looser ones counts it all."""
    return [*written(rule, field, general, own, DUTIES['a clinic']),
            policy('kept', {**rule, field: kept}, scope, overrides=[uid('general')])]


def with_kept_mornings(limit, mornings, afternoons, stays, clinic='elsewhere', second=True):
    """The first person's mornings are filled and stay, the afternoons (day, clinic) are open. `second`: another person is free."""
    duties = [*((day, 'day', clinic) for day in mornings), *((day, 'day', where) for day, where in afternoons)]
    data = rota(duties, limit, placed=False)
    data['workspace']['ends_on'] = '2027-07-05'
    if second:
        data['eligibilities'] += [{**row, 'id': uid('second' + row['id']), 'person_id': uid('p1')} for row in data['eligibilities']]
    kept = data['shifts'][:len(mornings)]
    for n, shift in enumerate(data['shifts']):
        hours = ('08:00', '12:00') if n < len(kept) else ('13:00', '17:00')
        shift.update({key: f"{shift['start'][:10]}T{clock}:00+00:00" for key, clock in zip(('start', 'end'), hours)})
    if stays == 'outside commitment':
        data['availability'] += [{'id': 'outside' + shift['id'], 'person_id': uid('p0'), 'kind': 'external_commitment',
                                  'start': shift['start'], 'end': shift['end']} for shift in kept]
        data['shifts'], data['focus_ids'] = data['shifts'][len(kept):], data['focus_ids'][len(kept):]
    elif stays == 'another department':
        changed(data, duties, other_department=range(len(kept)))
    else:
        for shift in kept:
            shift.update(locked=True, participants=[participant(shift['id'], uid('p0'), shift['start'], shift['end'])])
    return data


def given(shift, person):
    return [*shift['participants'], participant(shift['id'], uid(person), shift['start'], shift['end'])]


def filled(data):
    """For each scheduler: who gets which open duty, {date: person}, and the limits that the check then finds broken."""
    out = []
    for engine in (basic, cp_sat):
        result, done = engine(copy.deepcopy(data), 6, deterministic=True), copy.deepcopy(data)
        people = {row['shift_id']: 'p0' if row['participant']['person_id'] == uid('p0') else 'p1' for row in result['additions']}
        for shift in done['shifts']:
            if shift['id'] in people:
                shift['participants'] = given(shift, people[shift['id']])
        out.append(({shift['start'][:10]: people[shift['id']] for shift in done['shifts'] if shift['id'] in people}, cited(done)))
    return out


def only_somebody_else(data, there, other):
    """The open duty at the clinic (on the day `there`) would break its limit for the first person; the one on `other` is free."""
    assert cited(data) == set()
    wrong = copy.deepcopy(data)
    duty = next(shift for shift in wrong['shifts'] if shift['start'][:10] == there and not shift['participants'])
    duty['participants'] = given(duty, 'p0')
    assert cited(wrong) == {'own'}
    second = any(row['person_id'] == uid('p1') for row in data['eligibilities'])
    for places, found in filled(data):
        assert (places.get(there), other in places, found) == ('p1' if second else None, True, set())


@pytest.mark.parametrize('second', [True, False], ids=['two people', 'one person'])
@pytest.mark.parametrize('stays', STAYS)
@pytest.mark.parametrize('kind', KEPT)
def test_kept_work_does_not_open_the_clinics_limit_for_a_new_duty(kind, stays, second):
    """The clinic's number holds only for a run that ends with a duty there. The kept work alone is under its own number, and
    over the clinic's as soon as its last day has a duty at the clinic: the first person cannot have that one."""
    name, general, own, stay, mornings = KEPT[kind]
    limit = two_looser(KINDS[name][0], 'maximum', general, own, stay)
    data = with_kept_mornings(limit, mornings, [(mornings[-1], 'own'), (8, 'elsewhere')], stays, second=second)
    only_somebody_else(data, {'days': '2027-06-17', 'weekends': '2027-07-03'}[kind], '2027-06-22')


@pytest.mark.parametrize('clinic', ['own', 'elsewhere'])
@pytest.mark.parametrize('kind', KEPT)
def test_kept_work_that_is_over_a_limit_leaves_the_rest_of_the_rota_to_plan(kind, clinic):
    """Nothing a run decides can repair the kept work: it is reported, and the open duties are still filled."""
    name, _, _, _, mornings = KEPT[kind]
    over, wide = len(mornings) - 1, len(mornings) + 1
    limit = written(KINDS[name][0], 'maximum', *((wide, over) if clinic == 'own' else (over, wide)), DUTIES['a clinic'])
    data = with_kept_mornings(limit, mornings, [(8, 'elsewhere'), (9, 'own')], 'locked here', clinic)
    assert cited(data) == {'own' if clinic == 'own' else 'general'}
    assert [len(places) for places, _ in filled(data)] == [2, 2]
    # The question whether it can be planned at all has no second pass that makes room for a broken limit.
    result = cp_sat(copy.deepcopy(data), 6, deterministic=True, feasibility_only=True)
    assert (result['status'], len(result['additions'])) == ('candidate_feasible', 2)


@pytest.mark.parametrize('second', [True, False], ids=['two people', 'one person'])
def test_kept_weekends_do_not_open_the_clinics_number_of_weekends_a_month(second):
    """The afternoon at the clinic is on a weekend that is worked already: it adds the clinic's number and no weekend."""
    limit = two_looser({'kind': 'block_quota', **SPAN, **PERIODS['weekends a month'][0]}, 'amount', 0, 1, 3)
    data = with_kept_mornings(limit, [5, 12], [(12, 'own'), (8, 'elsewhere')], 'locked here', second=second)
    only_somebody_else(data, '2027-06-26', '2027-06-22')


@pytest.mark.parametrize('second', [True, False], ids=['two people', 'one person'])
def test_kept_mondays_do_not_open_the_clinics_number_for_each_weekday(second):
    """Two kept Mondays are under their own number and over the clinic's, which a duty there on a Tuesday would bring in."""
    rule = {'kind': 'max_duties', 'window': 'rolling', 'window_days': 14, 'group_by': 'weekday'}
    data = with_kept_mornings(two_looser(rule, 'maximum', 0, 1, 3, {'weekdays': [0, 2]}), [0, 7], [(8, 'own'), (9, 'elsewhere')], 'locked here', second=second)
    only_somebody_else(data, '2027-06-22', '2027-06-23')


# What the check says, the other pages say too.

def everywhere(kind, duties, limit):
    """{reader: the limits it holds against the work of the first week, with the number}: the check of a rota one duty
    over each limit, the person's workload page and the page of who a rule reaches."""
    data = rota(duties, limit)
    data = EvaluationSnapshot({**data, '_person_rows': index_person_rows(data)})
    names, first, last = {p['id']: p['name'] for p in limit}, date(2027, 6, 14), date(2027, 6, 21)
    span = [datetime.combine(day, time(), timezone.utc) for day in (first, last)]
    tight = copy.deepcopy(limit)
    for n, p in enumerate(tight):  # the second one stays the looser one
        p['definition']['rule'].update({key: (1 + n / 2) * (0.5 if key == 'hours' else 1) for key in ('hours', 'maximum') if key in p['definition']['rule']})
    out = {'check': cited(rota(duties, tight))}
    if kind in ('hours a week', 'duties a week'):
        out['workload'] = {row['policy_name'] for row in person_workload._limits(data, uid('p0'), first, last)}
    details = reach(data, limit, *span, details=True)['details']
    out['reach'] = {names[i] for i, detail in details.items() for line in detail['lines'] for person in line['people'] if person['person_id'] == uid('p0')
                    for count in person['counts'] if count['actual']}
    return out


@pytest.mark.parametrize('where,names', [(('elsewhere', 'elsewhere'), {'general'}), (('own', 'own'), {'own'}), (('own', 'elsewhere'), {'general', 'own'})],
                         ids=['never at the clinic', 'only at the clinic', 'at both'])
@pytest.mark.parametrize('kind', ['hours a week', 'duties a week', 'days in a row'])
def test_check_and_pages_name_the_same_limits(kind, where, names):
    """A clinic's number is not held against a week without work there, and the general one is not left out."""
    duties = mixed(kind, *where)[1:5]
    said = everywhere(kind, duties, pair(kind, KINDS[kind][3], DUTIES['a clinic']))
    assert set(map(frozenset, said.values())) == {frozenset(names)}, said


@pytest.mark.parametrize('clinic,offered', [('own', True), ('elsewhere', False)])
def test_the_staff_picker_offers_whom_the_check_allows(clinic, offered):
    """Everyone one weekend in a row, two up to a weekend at the clinic. The place is open on the weekend after one there."""
    duties = [(5, 'day', 'own'), (12, 'day', clinic)]
    limit = written(KINDS['weekends in a row'][0], 'maximum', 1, 2, DUTIES['a clinic'])
    assert (cited(rota(duties, limit)) == set()) is offered
    data = rota(duties, limit)
    data['shifts'][1]['participants'] = []
    rows, _ = staffing.check_people(data, data['shifts'][1], None, [uid('p0')])
    assert [row['status'] for row in rows] == ['ok' if offered else 'blocked']


@pytest.mark.parametrize('names,found', [('a clinic', set()), (None, {'general'})], ids=['at the clinic', 'elsewhere'])
def test_the_last_day_of_a_run_keeps_its_side_of_the_midnight_at_which_a_rule_begins(names, found):
    """Everyone two days in a row, a clinic nine from Wednesday on. Monday by day, Tuesday's night into Wednesday: the evening
    is the second day of the general limit, and Wednesday has the clinic's number when the night is there."""
    limit = written(KINDS['days in a row'][0], 'maximum', 2, 9, DUTIES['a clinic'], starts_on='2027-06-16')
    assert cited(rota([(0, 'day', 'elsewhere'), (1, 'night', 'own' if names else 'elsewhere')], limit)) == found


# Not repaired yet: an advice "about so many in a period" (#4930).

def test_an_advice_about_so_many_in_a_period_still_loses_its_general_line():
    about = [{**row, 'definition': {**row['definition'], 'rule': {**row['definition']['rule'], 'comparison': 'target'}}}
             for row in limits('duties a month', 4, DUTIES['a clinic'], 'advisory')]
    named = {row['policy_name'] for row in evaluate(rota(six(), about))['quota_report']['rows'] if row['person_id'] == uid('p0')}
    assert named == {'own'}


def test_clinic_override_of_rank_scoped_general_quota_is_reported_once():
    """A clinic replacement of a rank-scoped quota has one canonical report row per person and period."""
    common = {'kind': 'block_quota', **SPAN, 'metric': 'scheduled_hours', 'window_alignment': 'calendar_month',
              'comparison': 'maximum', 'amount': 40}
    general = policy('rank general', common, all_of(one_of('category_ids', RANK)))
    clinic = policy('rank clinic', {**common, 'amount': 48},
                    all_of(one_of('category_ids', RANK), *DUTIES['a clinic']['conditions']['conditions']),
                    overrides=[general['id']])
    data = rota(six('own'), [general, clinic])
    rows = evaluate(data)['quota_report']['rows']
    keys = {(row['policy_id'], row['person_id'], row['amount'], row['starts_on'], row['ends_on']) for row in rows}
    assert len(rows) == len(keys) == 2


@pytest.mark.parametrize('scope', [all_of({'field': 'date', 'op': 'between', 'value': ['2027-06-01', '2027-06-20']}), {'weekdays': [0, 1, 2, 3, 4, 5]}],
                         ids=['dates', 'weekdays'])
@pytest.mark.parametrize('names', DUTIES)
def test_a_limit_of_some_days_keeps_its_share_beside_a_rule_for_a_part_of_the_work(names, scope):
    """The share follows the limit's own days that are left for the person; a rule for a part of the work takes no day away."""
    share = {'proration_bounds': 'both', 'proration_basis': 'department_days', 'rounding': 'down'}
    found = []
    for replaces in (True, False):
        limit = limits('hours a month', 48, DUTIES[names], replaces=replaces, **share)
        limit[0]['definition']['scope'] = {**limit[0]['definition']['scope'], **scope}
        found.append([row for row in evaluate(rota(six(), limit))['quota_report']['rows'] if row['policy_id'] == uid('general')])
    assert [row['proration'] for row in found[0]] == [row['proration'] for row in found[1]] and found[0]


@pytest.mark.parametrize('late', [True, False], ids=['from the 21st', 'until the 20th'])
@pytest.mark.parametrize('hours,found', [(32, []), (48, ['general'])])
def test_a_shared_out_limit_counts_the_whole_month_against_the_share_of_the_whole_month(hours, found, late):
    """100 hours a month are 45 for the ten planned working days. Somebody's own rule for a part of them leaves that share."""
    share = {'proration_bounds': 'both', 'proration_basis': 'department_days', 'rounding': 'down'}
    limit = limits('hours a month', 200, all_of(PEOPLE['a person']), **share)
    limit[0]['definition']['rule']['amount'] = 100
    limit[1].update({'starts_on': '2027-06-21'} if late else {'ends_on': '2027-06-21'})
    each = hours // 16
    duties = [(day, 'day', 'elsewhere') for first in (0, 7) for day in range(first, first + each)]
    assert [name for name, *_ in reported(rota(duties, limit))] == found
    assert placed(rota(duties, limit, placed=False)) == min(5, len(duties))


@pytest.mark.parametrize('late', [True, False], ids=['begins', 'ends'])
@pytest.mark.parametrize('part', [one_of('service_ids', CLINIC), {'weekdays': [0, 1]}], ids=['at a clinic', 'on Mondays and Tuesdays'])
def test_a_shared_out_limit_for_a_rank_and_a_part_of_the_work_keeps_the_share_of_the_month(part, late):
    """The rank begins or ends on the 21st. Its limit counts the work of the whole month, so its share is that of the whole month."""
    share = {'proration_bounds': 'both', 'proration_basis': 'department_days', 'rounding': 'down'}
    rank = one_of('category_ids', RANK)
    scope = {**all_of(rank), **part} if 'weekdays' in part else all_of(rank, part)

    def month(days, **more):
        limit = limits('hours a month', 30, scope, **share)
        limit[0]['definition']['rule']['amount'] = 20
        data = rota([(day, 'day', 'own') for day in days], limit, **more)
        [mine] = [row for row in data['memberships'] if row['person_id'] == uid('p0')]
        before, after = (OTHER_RANK, RANK) if late else (RANK, OTHER_RANK)
        data['memberships'] = [row for row in data['memberships'] if row is not mine] + [
            {**mine, 'id': uid('until'), 'ends_on': '2027-06-21', 'category_id': before},
            {**mine, 'id': uid('from'), 'starts_on': '2027-06-21', 'category_id': after}]
        return data
    first = 7 if late else 0  # 8 hours and 16, all as that rank: the share of 30 is 13, that of the rank's own days would be 6
    assert reported(month([first])) == [] and placed(month([first], placed=False)) == 1
    assert reported(month([first, first + 1])) == [('own', 16.0, 'error')] and placed(month([first, first + 1], placed=False)) == 1


@pytest.mark.parametrize('period', [{'metric': 'duties'}, {'metric': 'duties', 'window_alignment': 'calendar_month'}], ids=['one block', 'a month'])
def test_a_lower_number_without_work_on_its_days_leaves_everyones_number(period):
    """Everyone 4 duties, one person 2 from 17 to 19 June by a rule that replaces it. With no work on those days the 2 say nothing,
    and everyone's 4 stop the same days as without that rule. With work on one of them the 2 count all of the period."""
    rule = {'kind': 'block_quota', 'comparison': 'maximum', 'starts_on': '2027-06-14', 'ends_on': '2027-07-01', **period}
    limit = written(rule, 'amount', 4, 2, all_of(PEOPLE['a person']), starts_on='2027-06-17', ends_on='2027-06-20')

    def on(days, policies, **more):
        return rota([(day, 'day', 'elsewhere') for day in days], policies, **more)
    for days in ([0, 1, 2], [0, 1, 2, 6], [0, 1, 2, 6, 7], [0, 1, 2, 6, 7, 8]):
        assert cited(on(days, limit)) == cited(on(days, limit[:1])) == ({'general'} if len(days) > 4 else set())
    assert placed(on([0, 1, 2, 6, 7], limit, placed=False)) == placed(on([0, 1, 2, 6, 7], limit[:1], placed=False)) == 4
    assert cited(on([0, 1, 3], limit)) == {'own'}


def test_a_lower_number_that_replaces_nothing_for_somebody_counts_the_whole_block():
    """Everyone's number is for another person only: nothing else would hold for this one, so their 2 count the whole block."""
    rule = {'kind': 'block_quota', 'comparison': 'maximum', 'metric': 'duties', 'starts_on': '2027-06-14', 'ends_on': '2027-07-01'}
    limit = written(rule, 'amount', 4, 2, all_of(PEOPLE['a person']), starts_on='2027-06-17', ends_on='2027-06-20')
    limit[0] = policy('general', {**rule, 'amount': 4}, all_of(one_of('person_ids', uid('p1'))))
    assert cited(rota([(day, 'day', 'elsewhere') for day in (0, 1, 2)], limit)) == {'own'}
