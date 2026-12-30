"""A number for a part of the work in place of everyone's limit (#4930): a stricter one stands beside the limit, a looser one
holds where all the work is its own. Each week goes through the check and through both schedulers."""
import random
from datetime import UTC, date, datetime, time

import pytest

from apps.api.services import person_workload, staffing
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.rule_map import reach
from packages.domain.validation import EvaluationSnapshot, finding_observations, index_person_rows
from tests.rota_strategies import CLINIC, RANK, policy, uid
from tests.test_lines_inside_a_week import catalogue, ranked
from tests.test_replaced_limits import (CODES, ELSEWHERE, OTHER_RANK, SECOND_WEEK, SPAN, WEEKLY, all_of, cited, evaluate, one_of, placed,
                                        rota)

THIRD = uid('clinic-c')
CLINICS = {'A': CLINIC, 'C': THIRD, 'E': ELSEWHERE}
THURSDAY = '2027-06-17'
AT = {name: all_of(one_of('service_ids', clinic)) for name, clinic in CLINICS.items()}
NIGHTS_AT_A = all_of(one_of('service_ids', CLINIC), one_of('assignment_type_ids', uid('night')))
HOURS, DAYS, WEEKENDS = WEEKLY['hours'], [({'kind': 'max_consecutive_days'}, 'maximum')], [({'kind': 'max_consecutive_weekends'}, 'maximum')]
QUOTA = HOURS[1:]
MONTH = {'window_alignment': 'calendar_month'}


def own(name, number, scope=None, replaces='general', **more):
    return name, number, scope or AT[name], replaces, more


def rules(form, general, exceptions):
    rule, field = form
    out = [policy('general', {**rule, field: general})]
    for name, number, scope, replaces, more in exceptions:
        dates = {key: more[key] for key in ('starts_on', 'ends_on') if key in more}
        settings = {key: value for key, value in more.items() if key not in dates}
        out.append({**policy(name, {**rule, **settings, field: number}, scope, overrides=[uid(replaces)]), **dates})
    return out


def week(work, limits, put=True):
    """`work`: a letter for the clinic of each day from Monday on ('.': free), or (day, type, clinic)."""
    duties = [(day, 'day', clinic) for day, clinic in enumerate(work) if clinic != '.'] if isinstance(work, str) else work
    data = rota([(day, kind, 'elsewhere') for day, kind, _ in duties], limits, placed=put)
    data['services'][THIRD] = {**data['services'][CLINIC], 'id': THIRD, 'name': 'Third synthetic clinic'}
    data['eligibilities'] += [{**row, 'id': uid('third' + row['id']), 'service_id': THIRD} for row in data['eligibilities'] if row['service_id'] == CLINIC]
    for shift, (_, _, clinic) in zip(data['shifts'], duties, strict=True):
        shift['service_ids'] = [CLINICS[clinic]]
    return data


# Everyone 40 hours a week, five days in a row or one weekend in a row. A day has 8 hours, a night 12. E: a clinic without
# a number of its own. (the limits written as, everyone's number, the exceptions, the work, what is broken, how many fit)
WEEKS = {
    '12 at A, 8 there and 16 elsewhere': (HOURS, 40, [own('A', 12)], 'AEE', set(), 3),
    '12 at A, 16 there': (HOURS, 40, [own('A', 12)], 'AA', {'A'}, 1),
    '12 at A, 8 there and 40 elsewhere': (HOURS, 40, [own('A', 12)], 'AEEEEE', {'general'}, 5),
    'the same number at A': (HOURS, 40, [own('A', 40)], 'AAEEEE', {'general'}, 5),
    '48 at A, 48 there': (HOURS, 40, [own('A', 48)], 'AAAAAA', set(), 6),
    '48 at A, 56 there': (HOURS, 40, [own('A', 48)], 'AAAAAAA', {'A'}, 6),
    '48 at A, 24 there and 24 elsewhere': (HOURS, 40, [own('A', 48)], 'AAAEEE', {'general'}, 5),
    '12 at A and at C, 8 at each and 24 elsewhere': (HOURS, 40, [own('A', 12), own('C', 12)], 'ACEEE', set(), 5),
    '56 at A, 12 at C, 8 at each and 40 elsewhere': (HOURS, 40, [own('A', 56), own('C', 12)], 'ACEEEEE', {'general'}, 5),
    '48 at A, 56 at C, 24 at each': (HOURS, 40, [own('A', 48), own('C', 56)], 'AAACCC', set(), 6),
    '48 at A, 56 at C, 56 in all': (HOURS, 40, [own('A', 48), own('C', 56)], 'AAACCCC', {'A'}, 6),
    '12 at A from Thursday, 40 elsewhere': (HOURS, 40, [own('A', 12, starts_on=THURSDAY)], 'EEEAEE', {'general'}, 5),
    '12 at A, a night there into the week': (HOURS, 40, [own('A', 12)], [(6, 'night', 'A'), (8, 'day', 'E'), (9, 'day', 'E')], set(), 3),
    '8 on Mondays, a night into Tuesday': (HOURS, 40, [own('Mondays', 8, {'weekdays': [0]})],
                                           [(7, 'night', 'E'), *((day, 'day', 'E') for day in (9, 10, 11, 12))], {'general', 'Mondays'}, 4),
    '48 at A, 12 for nights there': (HOURS, 40, [own('A', 48), own('nights', 12, NIGHTS_AT_A, 'A')],
                                     [(0, 'night', 'A'), *((day, 'day', 'A') for day in (2, 3, 4, 5))], set(), 5),
    '12 at A, 24 for nights there': (HOURS, 40, [own('A', 12), own('nights', 24, NIGHTS_AT_A, 'A')],
                                     [(0, 'night', 'A'), (2, 'night', 'A'), (4, 'day', 'E'), (5, 'day', 'E')], set(), 4),
    '160 a month at A in place of 40 a week': (QUOTA, 40, [own('A', 160, **MONTH)], 'AAAAAA', {'general'}, 5),
    '3 days in a row at A, after two elsewhere': (DAYS, 5, [own('A', 3)], 'EEAAA', set(), 5),
    '3 days in a row at A, a day elsewhere between': (DAYS, 5, [own('A', 3)], 'AAEAA', set(), 5),
    '3 days in a row at A, 6 in all': (DAYS, 5, [own('A', 3)], 'AAAEEE', {'general'}, 5),
    '7 days in a row at A, the last day there': (DAYS, 5, [own('A', 7)], 'EEEEEAA', set(), 7),
    '7 days in a row at A, the last day elsewhere': (DAYS, 5, [own('A', 7)], 'AAEEEEE', {'general'}, 6),
    '2 weekends in a row at A, the last one there': (WEEKENDS, 1, [own('A', 2)], [(5, 'day', 'E'), (12, 'day', 'A')], set(), 2),
    '2 weekends in a row at A, the last one elsewhere': (WEEKENDS, 1, [own('A', 2)], [(5, 'day', 'A'), (12, 'day', 'E')], {'general'}, 1),
}


@pytest.mark.parametrize('name,form', [(name, form) for name, row in WEEKS.items() for form in row[0]],
                         ids=[f"{name} ({form[0]['kind']})" for name, row in WEEKS.items() for form in row[0]])
def test_the_check_and_both_schedulers_read_a_week_alike(name, form):
    _, general, exceptions, work, broken, fit = WEEKS[name]
    limits = rules(form, general, exceptions)
    assert cited(week(work, limits)) == broken
    assert placed(week(work, limits, put=False)) == fit


@pytest.mark.parametrize('form', HOURS, ids=['max_hours', 'block_quota'])
def test_a_stricter_number_reads_as_a_rule_that_replaces_nothing(form):
    """The same findings with and without the words "replaces": also for a rule that begins inside the week."""
    for work in ('AEE', 'AA.AA', 'AEEEEE'):
        limits = rules(form, 40, [own('A', 12, starts_on=THURSDAY)])
        beside = rules(form, 40, [own('A', 12, starts_on=THURSDAY)])
        beside[1]['definition']['overrides'] = []
        found = [[(row['message'], row['start'], row['detail']) for row in evaluate(week(work, rows))['findings'] if row['code'] in CODES]
                 for rows in (limits, beside)]
        assert found[0] == found[1]


LINES = {  # everyone's number and the first person's, the clinic's number and the first person's there
    'looser at A for this person only': ((40, None), (12, 48), {'AAAAAA': (set(), 6), 'AAAEEE': ({'general'}, 5), 'AAAAAAA': ({'A'}, 6)}),
    'stricter at A for this person only': ((40, None), (48, 12), {'AA': ({'A'}, 1), 'AEE': (set(), 3), 'AEEEEE': ({'general'}, 5)}),
    'the clinic looser than everyone, stricter than this person': ((40, 60), (48, None), {'AAAEEEE': (set(), 7), 'AAAAAAA': ({'A'}, 6)}),
    'the clinic stricter than everyone, looser than this person': ((48, 24), (40, None), {'AAAAA': (set(), 5), 'AAEE': ({'general'}, 3), 'AAAAAA': ({'A'}, 5)}),
}


@pytest.mark.parametrize('form', HOURS, ids=['max_hours', 'block_quota'])
@pytest.mark.parametrize('name', LINES)
def test_somebodys_own_number_is_what_is_compared(name, form):
    everyone, clinic, weeks = LINES[name]
    for work, (broken, fit) in weeks.items():
        limits = rules(form, everyone[0], [own('A', clinic[0])])
        for row, (_, line) in zip(limits, (everyone, clinic), strict=True):
            row['definition']['per_person'] = [{'person_id': uid('p0'), 'amount': line}] if line else []
        assert cited(week(work, limits)) == broken, work
        assert placed(week(work, limits, put=False)) == fit, work


@pytest.mark.parametrize('form', HOURS, ids=['max_hours', 'block_quota'])
def test_a_rank_that_changes_inside_the_week_has_the_number_of_its_rank(form):
    """60 for one rank and 24 for the other; 40 at the clinic is stricter for the first and looser for the second. The person
    changes from the first to the second on the second Monday."""
    limits = rules(form, 0, [own('A', 40)])
    limits[0]['definition'].update(listed_only=True, per_person=[
        {'category_ids': [rank], 'amount': amount} for rank, amount in ((RANK, 60), (OTHER_RANK, 24))])

    def case(first, second, put=True):
        duties = [(day + start, 'day', clinic) for start, work in ((0, first), (7, second)) for day, clinic in enumerate(work) if clinic != '.']
        data = week(duties, limits, put)
        [mine] = [row for row in data['memberships'] if row['person_id'] == uid('p0')]
        data['memberships'] = [row for row in data['memberships'] if row is not mine] + [
            {**mine, 'id': uid('until'), 'ends_on': SECOND_WEEK}, {**mine, 'id': uid('from'), 'starts_on': SECOND_WEEK, 'category_id': OTHER_RANK}]
        return data
    for first, second, broken, fit in (('AAAEEEE', 'AAAAA', set(), 12), ('AAAAAA', 'AAAA', {'A'}, 9), ('AAAEEEE', 'AAEE', {'general'}, 10)):
        assert cited(case(first, second)) == broken
        assert placed(case(first, second, put=False)) == fit


@pytest.mark.parametrize('form', HOURS, ids=['max_hours', 'block_quota'])
def test_a_rule_for_a_rank_is_what_the_clinics_number_is_compared_with(form):
    """Everyone 40, one rank 60 and the clinic 48, each in place of everyone's: for that rank the clinic is the stricter one."""
    limits = rules(form, 40, [own('rank', 60, all_of(one_of('category_ids', RANK))), own('A', 48)])
    other = rules(form, 40, [own('rank', 60, all_of(one_of('category_ids', OTHER_RANK))), own('A', 48)])
    for work, broken, fit in (('AAAEEEE', set(), 7), ('AAAAAAA', {'A'}, 6)):
        assert cited(week(work, limits)) == broken and placed(week(work, limits, put=False)) == fit
    assert cited(week('AAAEEEE', other)) == {'general', 'A'} and placed(week('AAAEEEE', other, put=False)) == 5


DAY_SHIFTS = all_of(one_of('assignment_type_ids', uid('day')))
EACH = all_of({**one_of('service_ids', CLINIC, THIRD), 'count': 'each'})
EACH_LINE = {'where': {'conditions': EACH['conditions']['conditions']}}
STEPS_BACK = {  # the limits, then (the work, what is broken, how many fit)
    'a number for each clinic': ([(40, None), own('each', 48, EACH)], [('AAAACCC', {'general'}, 5), ('AAAAAA', {'general'}, 5), ('AACC', set(), 4)]),
    'a limit for day shifts only': ([(40, DAY_SHIFTS), own('A', 48), own('C', 56)],
                                    [('AAAACCC', {'A'}, 6), ('AAAAAA', set(), 6), ('AAAEEE', {'general'}, 5)]),
    'a limit for one rank only': ([(40, all_of(one_of('category_ids', RANK))), own('A', 48), own('C', 56)],
                                  [('AAAACCC', {'A'}, 6), ('AAAAAA', set(), 6), ('AAAEEE', {'general'}, 5)]),
    'a chain through a rank': ([(40, None), own('rank', 24, all_of(one_of('category_ids', RANK))), own('A', 32, replaces='rank'), own('C', 40, replaces='rank')],
                               [('AAACC', {'A'}, 4), ('AAAA', set(), 4), ('AAEE', {'rank'}, 3)]),
}


@pytest.mark.parametrize('form', HOURS, ids=['max_hours', 'block_quota'])
@pytest.mark.parametrize('name', STEPS_BACK)
def test_a_limit_steps_back_only_for_a_line_that_stands_in_for_it(name, form):
    ((general, scope), *exceptions), weeks = STEPS_BACK[name]
    limits = rules(form, general, exceptions)
    limits[0]['definition']['scope'] = scope or {}
    for work, broken, fit in weeks:
        assert cited(week(work, limits)) == broken, work
        assert placed(week(work, limits, put=False)) == fit, work


@pytest.mark.parametrize('form', HOURS, ids=['max_hours', 'block_quota'])
@pytest.mark.parametrize('changes_on,work,broken,fit', [  # what is broken, the hours it counts
    (THURSDAY, [*((day, 'day', 'E') for day in range(3)), *((day, 'night', 'A') for day in (3, 4, 5))], ('A', 60), 5),
    ('2027-06-16', [(0, 'day', 'A'), (2, 'day', 'E'), *((day, 'night', 'E') for day in (3, 4, 5)), (6, 'day', 'E')], ('general', 52), 5),
], ids=['then the clinic', 'the clinic before'])
def test_where_a_rank_ends_the_clinics_number_counts_the_whole_week_and_everyones_its_own_days(form, changes_on, work, broken, fit):
    """Everyone 40, one rank 60, the clinic 48; 60 hours in a week in which the person leaves that rank."""
    def case(put=True):
        data = week(work, rules(form, 40, [own('rank', 60, all_of(one_of('category_ids', RANK))), own('A', 48)]), put)
        [mine] = [row for row in data['memberships'] if row['person_id'] == uid('p0')]
        data['memberships'] = [row for row in data['memberships'] if row is not mine] + [
            {**mine, 'id': uid('until'), 'ends_on': changes_on}, {**mine, 'id': uid('from'), 'starts_on': changes_on, 'category_id': OTHER_RANK}]
        return data
    found = [(row['message'], row['detail']['actual']) for row in evaluate(case())['findings'] if row['code'] in CODES]
    assert found == [broken]
    assert placed(case(put=False)) == fit


@pytest.mark.parametrize('ranks', ['a rule for the rank', 'a line for each rank'])
def test_a_clinics_stricter_number_counts_the_days_there_before_a_promotion(ranks):
    """Everyone 2 days in a row, the higher rank 5 (from Wednesday), the clinic 3; Monday to Thursday at the clinic."""
    def case(put=True):
        by_rule = ranks == 'a rule for the rank'
        limits = rules(DAYS[0], 2, [*([own('rank', 5, all_of(one_of('category_ids', RANK)))] if by_rule else []), own('A', 3)])
        if not by_rule:
            limits[0]['definition'].update(listed_only=True, per_person=[{'category_ids': [RANK], 'amount': 5}, {'category_ids': [OTHER_RANK], 'amount': 2}])
        data = week('AAAA', limits, put)
        [mine] = [row for row in data['memberships'] if row['person_id'] == uid('p0')]
        data['memberships'] = [row for row in data['memberships'] if row is not mine] + [
            {**mine, 'id': uid('until'), 'ends_on': '2027-06-16', 'category_id': OTHER_RANK}, {**mine, 'id': uid('from'), 'starts_on': '2027-06-16'}]
        return data
    assert [(row['message'], row['detail']['days']) for row in evaluate(case())['findings'] if row['code'] in CODES] == [('A', 4)]
    assert placed(case(put=False)) == 3


def test_somebodys_own_number_from_a_thursday_leaves_the_days_before_it_to_everyones():
    """Everyone 40 or 20, this person 60 from Thursday, the clinic 48: 24 hours elsewhere before it and 24 at the clinic after it."""
    for everyone, broken, fit in ((40, set(), 6), (20, {'general'}, 5)):
        limits = rules(HOURS[0], everyone, [own('A', 48)])
        limits[0]['definition']['per_person'] = [{'person_id': uid('p0'), 'amount': 60, 'starts_on': THURSDAY}]
        work = [*((day, 'day', 'E') for day in range(3)), *((day, 'day', 'A') for day in (3, 4, 5))]
        assert cited(week(work, limits)) == broken and placed(week(work, limits, put=False)) == fit


@pytest.mark.parametrize('measure', [{'overtime': 'exclude'}, {'window_alignment': 'rolling', 'window_days': 7},
                                     {'proration_basis': 'eligible_duty_days', 'proration_bounds': 'both'}], ids=['overtime', 'period', 'share'])
def test_a_number_of_another_measure_loosens_nothing(measure):
    limits = rules(QUOTA[0], 40, [own('A', 60, **measure)])
    assert 'general' in cited(week('AAAAAA', limits))
    assert placed(week('AAAAAA', limits, put=False)) == 5


def test_the_dates_of_a_repeating_limit_are_no_other_measure():
    limits = rules(QUOTA[0], 40, [own('A', 60)])
    limits[1]['definition']['rule'].update(starts_on='2027-06-07', ends_on=None, repeat=True)
    assert SPAN['starts_on'] != '2027-06-07' and cited(week('AAAAAA', limits)) == set()


def test_a_stricter_rule_for_a_rank_still_has_all_their_work():
    limits = rules(HOURS[0], 40, [own('rank', 24, all_of(one_of('category_ids', RANK)))])
    assert cited(week('AEEE', limits)) == {'rank'} and placed(week('AEEE', limits, put=False)) == 3


# The person's workload page, the page of who a rule reaches and the staff picker.

def pages(work, limits):
    """{limit: hours it counts for the first person} as the workload page and the reach page say it. One row for each."""
    data = week(work, limits)
    data = EvaluationSnapshot({**data, '_person_rows': index_person_rows(data)})
    first, last = date(2027, 6, 14), date(2027, 6, 21)
    span = [datetime.combine(day, time(), UTC) for day in (first, last)]
    workload = [(row['policy_name'], row['actual']) for row in person_workload._limits(data, uid('p0'), first, last)]
    names = {row['id']: row['name'] for row in limits}
    reached = [(names[i], count['actual']) for i, detail in reach(data, limits, *span, details=True)['details'].items() for line in detail['lines']
               for person in line['people'] if person['person_id'] == uid('p0') for count in person['counts'] if count['actual']]
    return sorted(workload), sorted(set(reached)), len(reached)


@pytest.mark.parametrize('number,somebody,work,counted', [
    (12, None, 'AEE', [('A', 8), ('general', 24)]), (12, None, 'EE', [('general', 16)]), (48, None, 'AA', [('A', 16)]),
    (48, None, 'AEE', [('A', 24), ('general', 24)]),
    (48, 'p1', 'AEE', [('A', 24), ('general', 24)]), (48, 'p0', 'AEE', [('A', 8), ('general', 24)]),
], ids=['stricter', 'stricter, no work there', 'looser, only there', 'looser, at both', 'looser for all but another person', 'stricter for this person'])
def test_the_pages_count_what_the_check_counts(number, somebody, work, counted):
    limits = rules(HOURS[0], 40, [own('A', number)])
    if somebody:  # 60 hours in all
        limits[0]['definition']['per_person'] = [{'person_id': uid(somebody), 'amount': 60}]
    workload, reached, rows = pages(work, limits)
    assert [row for row in workload if row[1]] == counted
    assert reached == counted and rows == len(counted)


@pytest.mark.parametrize('first,offered', [('A', False), ('E', True)])
def test_the_staff_picker_reads_a_stricter_number(first, offered):
    """Two weekends in a row for everyone, one at A."""
    data = week([(5, 'day', first), (12, 'day', 'A')], rules(WEEKENDS[0], 2, [own('A', 1)]))
    data['shifts'][1]['participants'] = []
    rows, _ = staffing.check_people(data, data['shifts'][1], None, [uid('p0')])
    assert [row['status'] for row in rows] == ['ok' if offered else 'blocked']


def test_the_quota_report_has_one_row_for_a_number_that_is_looser_for_some():
    limits = rules(QUOTA[0], 40, [own('A', 48)])
    limits[0]['definition']['per_person'] = [{'person_id': uid('p1'), 'amount': 60}]
    rows = [row for row in evaluate(week('AEE', limits))['quota_report']['rows'] if row['policy_name'] == 'A' and row['person_id'] == uid('p0')]
    assert [(row['starts_on'], row['actual']) for row in rows if row['actual']] == [('2027-06-14', 24)]


def with_others(form, severity, others):
    """32 hours at A, which allows 24, and 40 in all; everyone 16. Another person's or another rank's number makes A looser for some only."""
    limits = rules(form, 16, [own('A', 24), *([own('rank', 60, all_of(one_of('category_ids', OTHER_RANK)))] if others == 'a rank' else [])])
    limits[0]['definition']['per_person'] = [{'person_id': uid('p1'), 'amount': 60}] if others == 'a person' else []
    for row in limits:
        row['definition']['severity'] = severity
    return limits


@pytest.mark.parametrize('others,severity', [('a person', 'mandatory'), ('a person', 'advisory'), ('a rank', 'advisory')])
@pytest.mark.parametrize('form', HOURS, ids=['max_hours', 'block_quota'])
def test_other_peoples_numbers_add_no_second_finding_and_no_weight(form, others, severity):
    def read(others):
        limits = with_others(form, severity, others)
        found = sorted((row['message'], row['detail']['actual']) for row in evaluate(week('AAAAE', limits))['findings'] if row['code'] in CODES)
        if severity == 'mandatory':
            return found, None
        result = cp_sat(week('AAAAE', limits, put=False), 6, deterministic=True)
        assert len(result['additions']) == 5
        return found, [(row['name'], row['value']) for row in result['objectives']]
    alone, beside = read(None), read(others)
    assert alone == beside and alone[0] == [('A', 40), ('general', 40)]


def told_of_each(data):
    """The broken numbers for each clinic: (number, count)."""
    out = {'A': [], 'C': []}
    for f in finding_observations(evaluate(data)):
        if f['severity'] == 'error' and f['code'] in CODES:
            [clinic] = [name for name in out if CLINICS[name] in str(f['detail']['count_bucket'])]
            out[clinic].append((f['detail'].get('amount', f['detail'].get('maximum', f['detail'].get('hours'))), f['detail']['actual']))
    return {name: sorted(rows) for name, rows in out.items()}


@pytest.mark.parametrize('kind,rule,field,one', [
    ('duties a week', {'kind': 'max_duties', 'window': 'week'}, 'maximum', 1), ('hours a week', {'kind': 'max_hours', 'window': 'week'}, 'hours', 8),
    ('a quota', {**QUOTA[0][0], 'metric': 'duties'}, 'amount', 1)], ids=lambda value: value if isinstance(value, str) else '')
def test_each_clinic_counts_as_if_there_were_no_other(kind, rule, field, one):
    """A rank, or an own number, for some days in the middle. "Each" is one limit for each clinic: the last duty of one clinic neither
    ends nor begins another number in the other one. The scheduler places no more than that allows."""
    rng, hit = random.Random(kind), 0

    def rotas(work, numbers, first, end, put=True):
        limits = catalogue(rule, field, ('general', numbers[0] * one, None, EACH_LINE), ('middle', numbers[1] * one, all_of(one_of('category_ids', OTHER_RANK)), EACH_LINE))
        return ranked(week(work, limits, put), (one_of('category_ids', RANK), 0), (one_of('category_ids', OTHER_RANK), first), (one_of('category_ids', RANK), end))
    for n in range(40):
        work, numbers, first = ''.join(rng.choice('AAACC.') for _ in range(7)), (rng.randint(1, 4), rng.randint(0, 3)), rng.randint(1, 4)
        work, numbers, first, end = ('AAAC...', (4, 1), 2, 3) if n == 0 else (work, numbers, first, first + rng.randint(1, 2))
        together = told_of_each(rotas(work, numbers, first, end))
        for name, broken in together.items():
            alone = ''.join(at if at == name else '.' for at in work)
            assert broken == (told_of_each(rotas(alone, numbers, first, end))[name] if name in work else []), (work, numbers, first, end, name)
        hit += any(together.values())
        if n < 4:
            empty = rotas(work, numbers, first, end, put=False)
            result = cp_sat(empty, 5, deterministic=True)
            chosen = {row['shift_id'] for row in result['additions']}
            taken = ''.join(work[day] if day in {d for d, shift in zip([i for i, at in enumerate(work) if at != '.'], empty['shifts'], strict=True) if shift['id'] in chosen} else '.'
                            for day in range(7))
            assert taken.strip('.') and not any(told_of_each(rotas(taken, numbers, first, end)).values()), (work, numbers, first, end, taken)
    assert hit > 15
