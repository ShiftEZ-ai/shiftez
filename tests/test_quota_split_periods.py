"""A counting period split across rotas: only days that can hold a counted duty ask for one, and the parts add up."""
import copy
from datetime import date, timedelta
from fractions import Fraction
import math
import sys
import time

import pytest

from packages.contracts.schemas import DateSetInput, QuotaProration
from packages.domain import quotas
from packages.domain.quotas import planned_amount, window_proration
from packages.domain.validation import evaluate, index_person_rows
from .test_exact_workload_proration import csv_records, duty
from .test_finding_causes import cause_data, cause_snapshot, uid
from .test_quota_working_day_proration import add_quota, checked_row, working_data

# The fixture calendar works Sunday to Thursday; 2026-09-27 is a Sunday.
WEEK = ('2026-09-27', '2026-10-04')
FOUR_DAYS = [6, 0, 1, 2]


def period(data, first, last):
    """Plan only [first, last), keeping the fixture's duty when it lies inside."""
    data['workspace'].update(starts_on=first, ends_on=last)
    data['shifts'] = [row for row in data['shifts'] if first <= row['start'][:10] < last]
    data['focus_ids'] = [row['id'] for row in data['shifts']]


@pytest.mark.parametrize('basis', ['department_days', 'rotation_weekdays'])
@pytest.mark.parametrize('policy', [{'comparison': 'minimum'}, {'comparison': 'target'},
                                    {'comparison': 'minimum', 'proration_bounds': 'minimum', 'rounding': 'up'}],
                         ids=['minimum', 'target', 'explicit'])
@pytest.mark.parametrize('first,last,amount', [('2026-09-29', '2026-10-04', 0), ('2026-09-28', '2026-10-04', 2),
                                               ('2026-09-27', '2026-09-28', 0), ('2026-09-27', '2026-09-29', 2)],
                         ids=['from-tuesday', 'from-monday', 'sunday-only', 'through-monday'])
def test_a_monday_rule_asks_only_the_part_that_holds_the_monday(working_data, basis, policy, first, last, amount):
    data, pid = working_data
    period(data, first, last)
    add_quota(data, pid, amount=2, scope={'weekdays': [0]}, proration_basis=basis, **policy)
    frozen = copy.deepcopy(data)
    checked, row = checked_row(data)
    assert data == frozen
    assert row['amount'] == amount, row
    if amount:
        assert row['status'].startswith('below_')
        return
    assert row['status'] == 'met' and not any(f['code'].startswith('QUOTA_BELOW') for f in checked['findings'])
    proration = row['proration']
    assert (proration['working_days'], proration['full_working_days'], proration['weekdays']) == (0, 1, [0])
    assert 'unmatched_days' not in proration
    QuotaProration.model_validate(proration)


def test_leave_on_another_weekday_keeps_the_whole_monday_amount(working_data):
    data, pid = working_data
    data['availability'] = [{'id': uid('tuesday-leave'), 'person_id': pid, 'kind': 'approved_leave',
                             'start': '2026-09-29T00:00:00+02:00', 'end': '2026-09-30T00:00:00+02:00'}]
    add_quota(data, pid, amount=6, scope={'weekdays': [0]})
    _, row = checked_row(data)
    assert row['amount'] == 6 and not row.get('proration')


def date_scope(data, kind, day):
    """A rule for one date, named directly or through a date set."""
    if kind == 'date':
        line = {'field': 'date', 'op': 'is', 'value': day}
    else:
        ident = uid('counted-dates')
        data['date_sets'][ident] = {'id': ident, **DateSetInput(name='Synthetic counted dates', entries=[
            {'id': uid('counted-date'), 'name': 'Synthetic date', 'first_day': day, 'last_day': day}]).model_dump(mode='json')}
        line = {'field': 'date_set_ids', 'op': 'any', 'values': [ident]}
    return {'conditions': {'match': 'all', 'conditions': [line]}}


@pytest.mark.parametrize('comparison,settings', [('minimum', {}), ('target', {}),
                                                 ('minimum', {'proration_bounds': 'minimum'})],
                         ids=['minimum', 'target', 'explicit'])
@pytest.mark.parametrize('kind', ['date', 'date_set'])
@pytest.mark.parametrize('day,amount', [('2026-10-20', 0), ('2026-09-28', 6)], ids=['outside', 'inside'])
def test_a_full_week_without_a_matching_date_asks_for_nothing(working_data, comparison, settings, kind, day, amount):
    data, pid = working_data
    quota = add_quota(data, pid, amount=6, comparison=comparison, scope=date_scope(data, kind, day), **settings)
    quota['_quota_full_window'] = WEEK
    effective, proration = window_proration(data, quota, pid, 6, {}, [10_000])
    assert effective == amount
    if not amount:
        assert (proration['working_days'], proration['full_working_days'], proration['amount']) == (0, 0, 0)
        QuotaProration.model_validate(proration)
    checked = evaluate(data)
    assert checked['quota_report']['complete'], checked['findings']
    short = [f for f in checked['findings'] if f['code'].startswith('QUOTA_BELOW')]
    # The inside date is a Monday without any session: missing sessions never lower a full week.
    assert [f['detail']['amount'] for f in short] == ([6] if amount else [])


def test_a_full_week_away_on_the_only_monday_asks_for_nothing(working_data):
    data, pid = working_data
    data['availability'] = [{'id': uid('monday-leave'), 'person_id': pid, 'kind': 'approved_leave',
                             'start': '2026-09-28T00:00:00+02:00', 'end': '2026-09-29T00:00:00+02:00'}]
    add_quota(data, pid, amount=6, scope={'weekdays': [0]})
    _, row = checked_row(data)
    assert (row['amount'], row['status'], row['proration']['working_days']) == (0, 'met', 0)


@pytest.mark.parametrize('first,last,amount', [('2026-09-27', '2026-10-02', 0), ('2026-10-02', '2026-10-04', 3),
                                               ('2026-10-03', '2026-10-04', 2)])
def test_a_weekend_duty_rule_divides_by_the_closed_days_it_names(working_data, first, last, amount):
    data, pid = working_data
    period(data, first, last)
    add_quota(data, pid, amount=3, scope={'weekdays': [4, 5]})
    _, row = checked_row(data)
    assert row['amount'] == amount, row


@pytest.mark.parametrize('first,amount', [('2026-09-28', 1), ('2026-09-29', 0)])
def test_a_dated_condition_limits_the_days_like_a_weekday(working_data, first, amount):
    data, pid = working_data
    period(data, first, WEEK[1])
    add_quota(data, pid, amount=1, scope={'conditions': {'match': 'all', 'conditions': [
        {'field': 'date', 'op': 'is', 'value': '2026-09-28'}]}})
    _, row = checked_row(data)
    assert row['amount'] == amount, row


def test_chosen_proration_weekdays_are_kept_and_their_divergence_is_shown(working_data):
    data, pid = working_data
    period(data, '2026-09-29', WEEK[1])
    add_quota(data, pid, amount=1, scope={'weekdays': [0]}, proration_weekdays=[6, 0, 1, 2, 3])
    _, row = checked_row(data)
    # The department's alternative basis decides the amount. Four of its five days hold no Monday duty.
    assert (row['amount'], row['proration']['working_days'], row['proration']['full_working_days']) == (1, 3, 5)
    assert row['proration']['unmatched_days'] == 4
    assert '4 without a duty this rule counts' in row['display']
    QuotaProration.model_validate(row['proration'])
    add_quota(data, pid, amount=1, scope={'weekdays': [0]}, proration_weekdays=[0])
    _, row = checked_row(data)
    assert row['amount'] == 0 and 'unmatched_days' not in row['proration']


def target_parts(data, pid, amount, cuts, **settings):
    """Each part's amount when every earlier part is already planned, as adjacent rotas are."""
    quota = add_quota(data, pid, amount=amount, comparison='target', **settings)
    quota['_quota_full_window'] = WEEK
    edges, parts = [WEEK[0], *cuts, WEEK[1]], []
    for first, last in zip(edges, edges[1:]):
        period(data, first, last)
        data['quota_context']['planned_publication_intervals'] = [
            span for span in zip(edges, edges[1:]) if span[1] <= first]
        parts.append(window_proration(data, quota, pid, amount, {}, [10_000]))
    return parts


def test_five_over_four_days_split_one_and_three_stays_five(working_data):
    data, pid = working_data
    (first, _), (second, proration) = target_parts(data, pid, 5, ['2026-09-28'], proration_weekdays=FOUR_DAYS)
    assert (first, second) == (2, 3)  # Rounding each part up on its own asks for 2 + 4.
    assert (proration['working_days'], proration['full_working_days']) == (3, 4)
    assert (proration['earlier_days'], proration['earlier_amount']) == (1, 2)
    QuotaProration.model_validate(proration)


@pytest.mark.parametrize('settings', [{}, {'proration_weekdays': FOUR_DAYS}, {'proration_basis': 'rotation_weekdays'},
                                      {'metric': 'scheduled_hours'}], ids=['days', 'chosen', 'rotation', 'hours'])
def test_every_split_of_a_target_adds_up_to_its_amount(working_data, settings):
    data, pid = working_data
    days = [(date(2026, 9, 27) + timedelta(days=n)).isoformat() for n in range(1, 7)]
    for amount in (1, 2, 5, 7):
        for cuts in ([day] for day in days):
            assert sum(part for part, _ in target_parts(data, pid, amount, cuts, **settings)) == amount, cuts
        assert sum(part for part, _ in target_parts(data, pid, amount, days, **settings)) == amount


def test_only_a_known_neighbour_carries_a_share(working_data):
    data, pid = working_data
    period(data, '2026-09-28', WEEK[1])
    add_quota(data, pid, amount=5, comparison='target', proration_weekdays=FOUR_DAYS)
    _, row = checked_row(data)
    # No earlier rota is known, so nothing says who holds the first day's share.
    assert row['amount'] == 4 and 'earlier_days' not in row['proration']
    data['quota_context']['planned_publication_intervals'] = [('2026-09-27', '2026-09-28')]
    checked, row = checked_row(data)
    assert row['amount'] == 3
    [record] = csv_records(checked)
    assert (record['amount'], record['proration_earlier_days'], record['proration_earlier_amount']) == ('3', '1', '2')
    assert row['display'] == '0 of 3 (prorated: 3 of 4 days on selected weekdays, after 1 earlier with 2)'


def test_a_minimum_counts_its_neighbours_work_instead_of_giving_days_away(working_data):
    data, pid = working_data
    period(data, '2026-09-28', WEEK[1])
    earlier = uid('issued-first-part')
    data['quota_context'].update(planned_publication_intervals=[('2026-09-27', '2026-09-28')],
        publications=[{'publication_id': uid('issued-part'), 'sequence': 1, 'workspace_id': earlier}])
    for start in ('08:00', '13:00'):
        duty(data, pid, '2026-09-27', start=start, end=f'{int(start[:2]) + 4}:00', workspace_id=earlier)
    add_quota(data, pid, amount=5, proration_weekdays=FOUR_DAYS)
    _, row = checked_row(data)
    assert (row['actual'], row['amount'], row['status']) == (2, 4, 'below_minimum')
    assert 'earlier_days' not in row['proration']


def test_session_days_share_a_target_like_working_days(working_data):
    data, pid = working_data
    period(data, '2026-09-28', WEEK[1])
    [template] = data['shifts']
    for day in ('2026-09-27', '2026-09-28', '2026-09-29'):  # With Thursday's duty: four matching days.
        extra = {**copy.deepcopy(template), 'id': uid('matching-' + day), 'start': f'{day}T08:00:00+02:00',
                 'end': f'{day}T12:00:00+02:00'}
        if day == '2026-09-27':
            extra['workspace_id'] = uid('issued-first-part')
        else:
            data['focus_ids'].append(extra['id'])
        data['shifts'].append(extra)
    data['quota_context'].update(planned_publication_intervals=[('2026-09-27', '2026-09-28')],
        publications=[{'publication_id': uid('issued-part'), 'sequence': 1, 'workspace_id': uid('issued-first-part')}])
    add_quota(data, pid, amount=5, comparison='target', proration_basis='countable_session_days')
    _, row = checked_row(data)
    assert (row['amount'], row['proration']['earlier_days'], row['proration']['earlier_amount']) == (3, 1, 2)


def test_planned_amount_rounds_the_running_total():
    assert planned_amount(5, 1, 4, math.ceil) == (Fraction(5, 4), 2, 0)
    assert planned_amount(5, 3, 4, math.ceil, earlier=1) == (Fraction(15, 4), 3, 2)
    assert planned_amount(2.5, 3, 4, math.ceil, earlier=1)[1:] == (1.5, 1)


@pytest.mark.parametrize('arguments,parts', [
    ((5, 3, 0), {'expected': (0, 0, 0)}),
    ((5, 3, -2), {'expected': (0, 0, 0)}),
    ((5, 3, 4), {'horizon': (2, 0), 'expected': (0, 0, 0)}),
    ((5, -3, 4), {'expected': (0, 0, 0)}),
    ((-5, 3, 4), {'expected': (0, 0, 0)}),
    ((5, 3, 4), {'earlier': -1, 'expected': (Fraction(15, 4), 4, 0)}),
    ((5, 9, 4), {'expected': (5, 5, 0)}),
    ((5, 3, 4), {'earlier': 3, 'expected': (Fraction(5, 4), 1, 4)}),
    ((5, 3, 4), {'earlier': 9, 'expected': (0, 0, 5)}),
    ((5, 4, 4), {'horizon': (9, 7), 'expected': (5, 5, 0)}),
    ((5, 4, 4), {'horizon': (-1, 7), 'expected': (0, 0, 0)}),
])
def test_planned_amount_stays_between_nothing_and_the_configured_amount(arguments, parts):
    expected = parts['expected']
    result = planned_amount(*arguments, math.ceil, **{k: v for k, v in parts.items() if k != 'expected'})
    assert result == expected
    assert result[1] + result[2] <= max(arguments[0], 0)


SIZES = (100, 200, 400)


def split_department(data, pid, basis, *, people, clinics):
    """Many people under one split target that names four weekdays, a skill and every clinic; one duty per clinic.
    Each person can work at one clinic and holds the skill only there, so every one of them needs a clinic search."""
    period(data, '2026-09-28', WEEK[1])
    department = data['workspace']['department_id']
    member = next(row for row in data['memberships'] if row['person_id'] == pid and row['department_id'] == department)
    person, template = data['people'][pid], copy.deepcopy(data['shifts'][0])
    service = data['services'][template['service_ids'][0]]
    audience = [uid(f'scale-person-{n}') for n in range(people)]
    services, skill = [uid(f'scale-clinic-{n}') for n in range(clinics)], uid('scale-skill')
    data['people'].update({ident: {**person, 'id': ident} for ident in audience})
    data['services'].update({ident: {**service, 'id': ident} for ident in services})
    data['capabilities'][skill] = {'id': skill, 'department_id': department, 'active': True, 'starts_on': '2020-01-01'}
    for n, ident in enumerate(audience):
        held = {'person_id': ident, 'department_id': department, 'service_id': services[n % clinics],
                'starts_on': '2020-01-01', 'ends_on': None}
        data['memberships'].append({**member, 'id': uid('scale-member-' + ident), 'person_id': ident})
        data['eligibilities'].append({**held, 'id': uid('scale-eligible-' + ident)})
        data['grants'].append({**held, 'id': uid('scale-grant-' + ident), 'capability_id': skill, 'revoked': False})
    earlier, data['shifts'], data['focus_ids'] = uid('scale-earlier-rota'), [], []
    for n, ident in enumerate(services):
        day = f'2026-09-{27 + n % 4}'  # Sunday lies in the earlier rota.
        row = {**copy.deepcopy(template), 'id': uid('scale-duty-' + ident), 'service_ids': [ident],
               'start': f'{day}T08:00:00+02:00', 'end': f'{day}T12:00:00+02:00'}
        if n % 4:
            data['focus_ids'].append(row['id'])
        else:
            row['workspace_id'] = earlier
        data['shifts'].append(row)
    data['quota_context'].update(planned_publication_intervals=[(WEEK[0], '2026-09-28')],
        publications=[{'publication_id': uid('scale-publication'), 'sequence': 1, 'workspace_id': earlier}])
    quota = add_quota(data, pid, amount=5, comparison='target', proration_basis=basis, scope={
        'weekdays': FOUR_DAYS, 'conditions': {'match': 'all', 'conditions': [
            {'field': 'service_ids', 'op': 'any', 'values': services},
            {'field': 'capability_ids', 'op': 'any', 'values': [skill]}]}})
    del quota['definition']['scope']['person_id']
    data['_person_rows'] = index_person_rows(data)
    if basis == 'department_days':
        return quota, audience, [3] * people  # Three of the four days, after the two already given to Sunday.
    # Only the duty at the person's own clinic matches: on Sunday the earlier rota has it, otherwise 5 / 4 rounds up.
    return quota, audience, [2 if n % clinics % 4 else 0 for n in range(people)]


def prorate_everyone(data, quota, audience):
    cache, budget = {}, [10 ** 7]
    data, quota = {**data, '_quota_witness_cache': {}}, {**quota, '_quota_full_window': WEEK}
    amounts = [window_proration(data, quota, ident, 5, cache, budget)[0] for ident in audience]
    return amounts, cache


def operations(work):
    """Python and C calls made by `work`: the same on every host, unlike its time."""
    count, previous = 0, sys.getprofile()

    def profile(_frame, event, _arg):
        nonlocal count
        count += event in ('call', 'c_call')

    sys.setprofile(profile)
    try:
        result = work()
    finally:
        sys.setprofile(previous)
    return count, result


@pytest.mark.parametrize('basis,growing', [
    ('department_days', ('people',)), ('department_days', ('clinics',)), ('department_days', ('people', 'clinics')),
    ('countable_session_days', ('people',)), ('countable_session_days', ('clinics',))],
    ids=['days-people', 'days-clinics', 'days-both', 'sessions-people', 'sessions-clinics'])
def test_split_weekday_proration_grows_at_most_linearly(working_data, record_property, basis, growing):
    source, pid = working_data
    counts = []
    for size in (SIZES[0], *SIZES):  # The first run only fills process-wide caches.
        data = copy.deepcopy(source)
        quota, audience, expected = split_department(
            data, pid, basis, **{'people': 8, 'clinics': 8, **dict.fromkeys(growing, size)})
        started = time.process_time()
        prorate_everyone(data, quota, audience)
        seconds = time.process_time() - started
        count, (amounts, cache) = operations(lambda: prorate_everyone(data, quota, audience))
        assert amounts == expected
        # The dates of the rule, or the sessions of its clinics, are worked out once for everyone.
        shared = 'quota_duty_dates' if basis == 'department_days' else 'proration_sessions'
        assert sum(key[0] == shared for key in cache) == 1
        counts.append(count)
        label = '+'.join(growing)
        record_property(f'{label}_{size}', f'{count} calls, {seconds:.3f} CPU s')
        print(f'{basis} {label}={size}: {count} calls, {seconds:.3f} CPU s')
    small, middle, large = counts[1:]
    # Twice the added people or clinics may add twice the calls. Work for every person at every clinic would add four
    # times as many when both grow.
    assert large - middle <= 2.5 * max(middle - small, 0) + 1000, counts


@pytest.mark.parametrize('people,clinics', [(400, 100), (100, 400), (400, 400)])
@pytest.mark.parametrize('shared', [False, True], ids=['one-clinic-duties', 'shared-duties'])
def test_a_large_clinic_skill_rule_stays_far_inside_the_context_budget(working_data, monkeypatch, people, clinics, shared):
    data, pid = working_data
    _, audience, expected = split_department(data, pid, 'department_days', people=people, clinics=clinics)
    for typ in data['types'].values():
        typ['definition']['allow_shared_services'] = shared
    # The whole report may use 65,536 contexts. One search per person, or per clinic, would already pass this ceiling.
    monkeypatch.setattr(quotas, 'MAX_SUBJECT_CONTEXTS', 64)
    checked = evaluate(data, quota_only=True, explain_findings=False)
    assert 'QUOTA_SCOPE_LIMIT' not in {f['code'] for f in checked['findings']}
    assert checked['quota_report']['complete'], checked['findings']
    amounts = {row['person_id']: row['amount'] for row in checked['quota_report']['rows']}
    assert amounts == dict(zip(audience, expected, strict=True))
