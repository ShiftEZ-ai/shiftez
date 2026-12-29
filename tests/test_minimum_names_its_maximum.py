"""A minimum that a mandatory maximum makes impossible names that maximum, in the finding, the Fix list and before a search."""
import copy

import pytest

from packages.contracts.schemas import FindingCause, FindingFixHint, ReadinessShortfall
from packages.domain.cp_sat import generate
from packages.domain.finding_causes import quota_shortfalls
from packages.domain.rota_summary import rota_summary, with_fix_list_context
from packages.domain.validation import evaluate, finding_observations
from .test_finding_causes import cause_data, cause_snapshot, finding, policy, quota, type_definition, uid  # noqa: F401 - pytest fixtures
from .test_planning_context import post
from .test_rule_catalogue_api import approve, line, person, propose

BOTH_DATABASES = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
DAYS = ('2026-10-05', '2026-10-06', '2026-10-07', '2026-10-08')


def sessions(data, *days):
    """One open session a day, and none besides."""
    type_definition(data, requirements=[])
    first = data['shifts'][0]
    data['shifts'][:] = [{**copy.deepcopy(first), 'id': uid('session-' + day), 'start': f'{day}T08:00:00+02:00',
                          'end': f'{day}T12:00:00+02:00'} for day in days]
    data['focus_ids'][:] = [s['id'] for s in data['shifts']]


def limit(data, pid, amount, *, name='Weekly cap', row=0, **changes):
    """A maximum in a rule of its own."""
    rule = quota(data, pid, comparison='maximum', amount=amount, **changes)
    rule.update(id=uid('maximum ' + name), name=name, template_line={'id': uid('line ' + name), 'line': row, 'slot': 'max'})
    return rule


def cause_of(data):
    frozen = copy.deepcopy(data)
    result = finding(data)
    assert data == frozen
    return result['cause'], result['fix_hints']


@pytest.mark.parametrize('most, free', [(0, 4), (1, 4), (3, 4)])
def test_a_maximum_in_another_rule_is_named_with_the_way_to_both_lines(cause_data, most, free):
    data, pid = cause_data
    sessions(data, *DAYS[:free])
    minimum, maximum = quota(data, pid, amount=4), limit(data, pid, most)
    cause, hints = cause_of(data)
    assert (cause['code'], cause['required'], cause['possible'], cause['actual']) == ('maximum_below_minimum', 4, most, 0)
    assert cause['maximum'] == {
        'rule_id': maximum['id'], 'rule_name': 'Weekly cap', 'line': 0, 'line_id': maximum['template_line']['id'], 'slot': 'max',
        'metric': 'duties', 'amount': most, 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'periods': 1, 'period_days': 7,
        'text': f"At least 4 here, {f'at most {most} from' if most else 'none allowed by'} Weekly cap, line 1"}
    assert [(h['action'], h['prefill']['rule_id'], h['prefill']['line_id']) for h in hints] == [
        ('open_rule', minimum['id'], None), ('open_rule', maximum['id'], maximum['template_line']['id'])]


@pytest.mark.parametrize('open_days', [(), DAYS[:1], DAYS[:3]])
def test_more_sessions_are_not_asked_for_when_they_cannot_help(cause_data, open_days):
    data, pid = cause_data
    sessions(data, *open_days)
    quota(data, pid, amount=4)
    limit(data, pid, 3)
    cause, hints = cause_of(data)
    assert cause['code'] == 'maximum_below_minimum' and cause['possible'] == len(open_days)
    assert {h['action'] for h in hints} == {'open_rule'}


def test_a_maximum_that_leaves_room_is_not_named(cause_data):
    data, pid = cause_data
    sessions(data, *DAYS)
    quota(data, pid, amount=2)
    limit(data, pid, 2)
    cause, _ = cause_of(data)
    assert (cause['code'], cause['possible']) == ('unfilled', 4) and 'maximum' not in cause


def test_an_advisory_maximum_is_not_named(cause_data):
    data, pid = cause_data
    sessions(data, *DAYS)
    quota(data, pid, amount=2)
    limit(data, pid, 0)['definition']['severity'] = 'advisory'
    cause, _ = cause_of(data)
    assert (cause['code'], cause['possible']) == ('unfilled', 4) and 'maximum' not in cause


@pytest.mark.parametrize('changes', [
    pytest.param({'scope': {'weekdays': [2]}}, id='other-days'),
    pytest.param({'metric': 'session_units'}, id='other-unit'),
    pytest.param({'overtime': 'exclude'}, id='overtime-stays-free'),
    pytest.param({'starts_on': '2026-10-11', 'ends_on': '2026-10-18'}, id='another-week'),
])
def test_a_maximum_that_does_not_count_the_same_work_is_not_named(cause_data, changes):
    data, pid = cause_data
    sessions(data, *DAYS)
    quota(data, pid, amount=2, overtime='include')
    limit(data, pid, 0, **{'overtime': 'include', **changes})
    cause, _ = cause_of(data)
    assert (cause['code'], cause['possible']) == ('unfilled', 4) and 'maximum' not in cause


@pytest.mark.parametrize('amount, code, possible', [(3, 'unfilled', 3), (4, 'maximum_below_minimum', 3)])
def test_dates_that_overlap_in_part_leave_the_other_days_free(cause_data, amount, code, possible):
    """Two sessions before the maximum starts and two under it: with at most 1 there, 3 can be reached and 4 cannot."""
    data, pid = cause_data
    sessions(data, *DAYS)
    quota(data, pid, amount=amount)
    limit(data, pid, 1, starts_on='2026-10-07', ends_on='2026-10-14')
    cause, _ = cause_of(data)
    assert cause['code'] == code
    if code == 'unfilled':
        assert 'maximum' not in cause
    else:
        assert cause['possible'] == possible
        assert cause['maximum']['text'] == 'At least 4 here, at most 1 from Weekly cap, line 1 (7–13 Oct 2026)'


def test_a_weekly_maximum_is_added_up_over_a_longer_minimum(cause_data):
    data, pid = cause_data
    data['workspace']['ends_on'] = '2026-10-18'
    sessions(data, '2026-10-05', '2026-10-06', '2026-10-12', '2026-10-13')
    quota(data, pid, amount=3, ends_on='2026-10-18')
    limit(data, pid, 1, ends_on='2026-10-18', window_alignment='calendar_week')
    cause, _ = cause_of(data)
    assert (cause['code'], cause['possible'], cause['maximum']['periods']) == ('maximum_below_minimum', 2, 2)
    assert cause['maximum']['text'] == 'At least 3 here, at most 1 a week from Weekly cap, line 1'


def test_a_maximum_over_other_weekend_days_is_not_taken_for_the_same_work(cause_data):
    data, pid = cause_data
    sessions(data, '2026-10-10')
    quota(data, pid, metric='weekends', amount=1, weekend_start=5, weekend_days=2)
    limit(data, pid, 0, metric='weekends', weekend_start=3, weekend_days=2)
    cause, _ = cause_of(data)
    assert (cause['code'], cause['possible']) == ('unfilled', 1) and 'maximum' not in cause


def test_a_wider_maximum_counts_the_work_of_a_narrower_minimum(cause_data):
    """Any duty type against one: nothing the minimum counts escapes. The other way round the other types stay free."""
    data, pid = cause_data
    sessions(data, *DAYS)
    own = data['shifts'][0]['assignment_type_id']
    quota(data, pid, amount=2, assignment_type_ids=[own])
    limit(data, pid, 1)
    assert cause_of(data)[0]['code'] == 'maximum_below_minimum'
    data['policies'].clear()
    data['shifts'].clear()
    quota(data, pid, amount=2)
    limit(data, pid, 1, assignment_type_ids=[own])
    assert cause_of(data)[0]['code'] == 'no_candidate_sessions'


def booked(data, pid, shift, **changes):
    shift['participants'] = [{'id': uid('booking ' + shift['id']), 'person_id': pid, 'start': shift['start'], 'end': shift['end'],
                              'participation': 'staff', 'overtime': False, 'team_lead': False}]
    shift.update(changes)


def feasible(data):
    result = generate(data, time_budget_seconds=10, workers=1, feasibility_only=True, deterministic=True)
    return result['solver_status'] in {'OPTIMAL', 'FEASIBLE'}


@pytest.mark.parametrize('counts, own_type, ceiling, possible', [
    (True, False, False, None),  # Two closed duties the maximum does not count, and one it allows.
    (True, False, True, None),   # A workload ceiling reads no closed session.
    (True, True, True, None),
    (True, True, False, 2),      # The maximum counts them too: they use it up.
    (False, False, False, 1)])   # They count for nobody.
def test_a_closed_session_that_counts_in_workload_is_part_of_the_proof(cause_data, counts, own_type, ceiling, possible):
    data, pid = cause_data
    sessions(data, *DAYS, '2026-10-09')
    kind = data['shifts'][0]['assignment_type_id']
    other = {**copy.deepcopy(data['types'][kind]), 'id': uid('other type'), 'name': 'Other type'}
    data['types'][other['id']] = other
    for shift in data['shifts'][3:]:
        booked(data, pid, shift, closed=True)
        if not own_type:
            shift.update(assignment_type_id=other['id'], type_snapshot=copy.deepcopy(other))
    policy(data, {'kind': 'absence_closure', 'exclude_from_workload_targets': not counts}, name='closure')
    quota(data, pid, amount=3)
    if ceiling:
        policy(data, {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, {'person_id': pid}, name='ceiling')
    else:
        limit(data, pid, 1, assignment_type_ids=[kind])
    cause, _ = cause_of(data)
    before = [(row['code'], row['possible']) for row in quota_shortfalls(data)]
    assert feasible(data) == (possible is None)
    if possible is None:
        assert (cause['code'], before) == ('unfilled', []) and 'maximum' not in cause
    else:
        assert (cause['code'], cause['possible']) == ('maximum_below_minimum', possible)
        assert before == [('MINIMUM_ABOVE_MAXIMUM', possible)]


def test_a_weekend_that_fixed_work_already_uses_is_free(cause_data):
    """The Friday stands outside the minimum's dates. The Saturday uses the same weekend, so the maximum allows it."""
    data, pid = cause_data
    sessions(data, '2026-10-09', '2026-10-10')
    booked(data, pid, data['shifts'][0], locked=True)
    weekend = {'metric': 'weekends', 'weekend_start': 4, 'weekend_days': 2}
    quota(data, pid, starts_on='2026-10-10', **weekend)
    limit(data, pid, 0, **weekend)
    cause, _ = cause_of(data)
    assert cause['code'] == 'unfilled' and 'maximum' not in cause
    assert quota_shortfalls(data) == [] and feasible(data)


@pytest.mark.parametrize('metric, least, possible, settings', [
    ('weekends', 2, 1, {'weekend_start': 4, 'weekend_days': 2}), ('scheduled_hours', 9, 8, {})])
def test_a_closed_booking_beside_an_open_session_is_counted_once(cause_data, metric, least, possible, settings):
    """Friday is closed and counts, Saturday is open: one weekend, or 4 and 4 hours. A maximum for another duty type names nothing."""
    data, pid = cause_data
    sessions(data, '2026-10-09', '2026-10-10')
    kind = data['types'][data['shifts'][0]['assignment_type_id']]
    other = data['types'][uid('other type')] = {**copy.deepcopy(kind), 'id': uid('other type'), 'name': 'Other type'}
    booked(data, pid, data['shifts'][0], closed=True)
    policy(data, {'kind': 'absence_closure', 'exclude_from_workload_targets': False}, name='closure')
    quota(data, pid, metric=metric, amount=least, **settings)
    limit(data, pid, 1, metric=metric, assignment_type_ids=[other['id']], **settings)
    cause, _ = cause_of(data)
    assert cause['code'] == 'capacity_short' and 'maximum' not in cause
    assert [row['code'] for row in quota_shortfalls(data)] == ['PERSON_MINIMUM_SHORTFALL'] and not feasible(data)
    assert cause['possible'] == quota_shortfalls(data)[0]['possible']
    data['policies'][-2]['definition']['rule']['amount'] = possible  # What both give together is enough.
    assert 'MINIMUM_ABOVE_MAXIMUM' not in {row['code'] for row in quota_shortfalls(data)} and feasible(data)


@pytest.mark.parametrize('kind', ['ceiling', 'duties', 'scheduled_hours', 'weekends'])
def test_a_kept_booking_with_a_typed_reason_does_not_use_up_the_maximum(cause_data, kind):
    """The check and Auto-schedule leave it out of the maximum where the rule allows exceptions, so a second duty still fits."""
    data, pid = cause_data
    sessions(data, '2026-10-09', '2026-10-12')
    data['workspace']['ends_on'] = '2026-10-18'
    if kind == 'weekends':
        data['shifts'][1].update(start='2026-10-16T08:00:00+02:00', end='2026-10-16T12:00:00+02:00')
    booked(data, pid, data['shifts'][0], locked=True)
    size, period = (4 if kind == 'scheduled_hours' else 1), {'ends_on': '2026-10-18'}
    if kind == 'ceiling':
        cap = policy(data, {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, {'person_id': pid}, name='ceiling')
        data['shifts'][1].update(start='2026-10-10T08:00:00+02:00', end='2026-10-10T12:00:00+02:00')
        quota(data, pid, amount=2, **period)
    else:
        period.update(metric=kind, **({'weekend_start': 4, 'weekend_days': 2} if kind == 'weekends' else {}))
        quota(data, pid, amount=2 * size, **period)
        cap = limit(data, pid, size, **period)
    cap['definition']['exception_allowed'] = True
    assert cause_of(data)[0]['code'] == 'maximum_below_minimum' and not feasible(data)
    data['shifts'][0]['participants'][0]['override_reason'] = 'Synthetic typed reason'
    assert cause_of(data)[0]['code'] == 'unfilled' and quota_shortfalls(data) == [] and feasible(data)
    cap['definition']['exception_allowed'] = False
    assert cause_of(data)[0]['code'] == 'maximum_below_minimum' and not feasible(data)


@pytest.mark.parametrize('start, end, typed, excused', [
    (13, 17, 'earlier', True), (13, 17, 'later', True), (11, 15, 'earlier', False), (11, 15, 'later', False)])
@pytest.mark.parametrize('kind', ['day', 'week', 'duties', 'scheduled_hours'])
def test_a_typed_reason_counts_in_the_proof_as_in_the_check(cause_data, kind, start, end, typed, excused):
    """Two locked duties of 4 hours, one with a reason, and an open one. A reason does not excuse a duty that overlaps other work.

    The check, explanation, readiness and Auto-schedule must agree on whether the reason excuses a kept duty."""
    data, pid = cause_data
    sessions(data, *DAYS[:3])
    first, second, third = data['shifts']
    second.update(start=f'{DAYS[0]}T{start}:00:00+02:00', end=f'{DAYS[0]}T{end}:00:00+02:00')
    day = DAYS[0] if kind == 'day' else DAYS[1]
    third.update(start=f'{day}T17:00:00+02:00', end=f'{day}T21:00:00+02:00')
    for shift in (first, second):
        booked(data, pid, shift, locked=True)
    (first if typed == 'earlier' else second)['participants'][0]['override_reason'] = 'Synthetic typed reason'
    size, metric = (4, kind) if kind == 'scheduled_hours' else (1, 'duties')
    quota(data, pid, metric=metric, amount=3 * size)
    if kind in {'day', 'week'}:
        cap, field = policy(data, {'kind': 'max_duties', 'maximum': 2, 'window': kind}, {'person_id': pid}, name='ceiling'), 'maximum'
    else:
        cap, field = limit(data, pid, 2 * size, metric=metric), 'amount'
    cap['definition']['exception_allowed'] = True

    # Where only one of the two duties fits, the check shows whether the reason leaves the other one out.
    cap['definition']['rule'][field] = size
    [found] = [f for f in evaluate(data)['findings'] if f['code'] in {'MAX_DUTIES', 'QUOTA_ABOVE_MAXIMUM'}]
    left_out = found['severity'] == 'warning'
    assert excused in {left_out, None}

    # Where two fit, the open one is possible only if the reason leaves one out.
    cap['definition']['rule'][field] = 2 * size
    cause, _ = cause_of(data)
    assert (cause['possible'] > 2 * size) == left_out
    assert cause['code'] == ('capacity_short' if kind == 'day' else 'maximum_below_minimum') or left_out
    assert (quota_shortfalls(data) == []) == left_out
    # A locked double booking leaves only an incomplete plan, which comes as near to the minimum as the limits allow.
    plan = generate(data, time_budget_seconds=10, workers=1, deterministic=True, diagnostic_proposal=True)
    assert plan['status'] == 'candidate_with_gaps'
    assert [(a['shift_id'], a['participant']['person_id']) for a in plan['additions']] == ([(third['id'], pid)] if left_out else [])


@pytest.mark.parametrize('absent', [False, True])
@pytest.mark.parametrize('kind', ['week', 'duties', 'scheduled_hours', 'weekends'])
def test_a_booking_with_a_typed_reason_that_may_move_can_also_stay(cause_data, kind, absent):
    """In Rebalance no booking is kept. Where this one stays, the check leaves it out of the maximum, so a second duty still fits.
    In protected time nobody could place it anew, but its reason lets it stay."""
    data, pid = cause_data
    sessions(data, '2026-10-09', '2026-10-16' if kind == 'weekends' else '2026-10-10')
    data['workspace']['ends_on'] = '2026-10-18'
    data['generation_options'] = {'mode': 'rebalance'}
    first, second = data['shifts']
    booked(data, pid, first)
    size, period = (4 if kind == 'scheduled_hours' else 1), {'ends_on': '2026-10-18', 'metric': 'duties' if kind == 'week' else kind}
    if kind == 'weekends':
        period.update(weekend_start=4, weekend_days=2)
    quota(data, pid, amount=2 * size, **period)
    cap = (policy(data, {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, {'person_id': pid}, name='ceiling') if kind == 'week'
           else limit(data, pid, size, **period))
    cap['definition']['exception_allowed'] = True
    assert (cause_of(data)[0]['code'], cause_of(data)[0]['possible']) == ('maximum_below_minimum', size)
    first['participants'][0]['override_reason'] = 'Synthetic typed reason'
    if absent:
        data['availability'].append({'id': uid('protected time'), 'person_id': pid, 'kind': 'protected_time',
                                     'start': first['start'], 'end': first['end']})
    assert 'maximum' not in cause_of(data)[0]
    assert 'MINIMUM_ABOVE_MAXIMUM' not in {row['code'] for row in quota_shortfalls(data)}
    assert absent or cause_of(data)[0]['code'] == 'unfilled' and quota_shortfalls(data) == []
    by_hand = copy.deepcopy(data)
    booked(by_hand, pid, by_hand['shifts'][1])
    assert not [f for f in evaluate(by_hand)['findings'] if f['severity'] == 'error' and f['person_id'] == pid]
    cap['definition']['exception_allowed'] = False
    assert cause_of(data)[0]['code'] == 'maximum_below_minimum'


def in_programme(data, pid, starts_on, ends_on):
    """The person is in a programme on these dates; the scope of that programme."""
    programme, department = uid('programme'), data['workspace']['department_id']
    data['programmes'][programme] = {'id': programme, 'name': 'Synthetic programme', 'revision': 1, 'active': True,
                                     'starts_on': '2020-01-01', 'ends_on': None, 'department_id': department}
    data['programme_memberships'].append({'id': uid('enrolled'), 'person_id': pid, 'programme_id': programme, 'starts_on': starts_on,
                                          'ends_on': ends_on, 'revision': 1, 'department_id': department})
    return {'conditions': {'conditions': [{'field': 'programme_ids', 'op': 'any', 'values': [programme]}]}}


@pytest.mark.parametrize('ends_on, free', [('2026-10-10', True), ('2026-10-11', False), ('2026-10-20', False)])
def test_a_maximum_counts_a_night_for_what_the_person_is_at_its_start(cause_data, ends_on, free):
    """The last night starts on 10 October. Whoever leaves the programme during it is still counted, whoever left before is not."""
    data, pid = cause_data
    sessions(data, '2026-10-05', '2026-10-06', '2026-10-10')
    data['shifts'][2].update(start='2026-10-10T20:00:00+02:00', end='2026-10-11T08:00:00+02:00')
    quota(data, pid, amount=3)
    limit(data, pid, 2, scope=in_programme(data, pid, '2020-01-01', ends_on))
    assert cause_of(data)[0]['code'] == ('unfilled' if free else 'maximum_below_minimum') and feasible(data) == free


@pytest.mark.parametrize('metric, least, most, settings', [
    ('scheduled_hours', 8, 6, {}), ('reserved_hours', 8, 6, {}), ('weekends', 1, 0, {'weekend_start': 6, 'weekend_days': 2}),
    ('workload_credit', 4, 3, {}), ('training_credit', 4, 3, {})])
def test_a_night_begun_before_the_period_counts_for_the_minimum_alone(cause_data, metric, least, most, settings):
    """A night into 11 October, where both periods begin. Its time after midnight is the minimum's; the maximum counts it only
    for whoever was in the programme when it started."""
    frozen, pid = cause_data
    for joined, free in (('2026-10-11', True), ('2026-10-10', False)):
        data = copy.deepcopy(frozen)
        data['workspace']['ends_on'] = '2026-10-18'
        sessions(data, '2026-10-10')
        data['shifts'][0].update(start='2026-10-10T20:00:00+02:00', end='2026-10-11T08:00:00+02:00')
        if metric.endswith('credit'):
            type_definition(data, **{metric + '_per_hour': 1})
        period = {'metric': metric, 'starts_on': '2026-10-11', 'ends_on': '2026-10-18', **settings}
        quota(data, pid, amount=least, **period)
        limit(data, pid, most, scope=in_programme(data, pid, joined, None), **period)
        assert (cause_of(data)[0]['code'] == 'unfilled', feasible(data)) == (free, free), joined


def test_more_sessions_are_not_asked_for_when_the_two_lines_name_different_people(cause_data):
    """A minimum for everyone and one person's maximum. A maximum for a skill, a clinic or some days can leave a new session free."""
    data, pid = cause_data
    sessions(data, DAYS[0])
    minimum = quota(data, pid, amount=3)
    minimum['definition']['scope']['person_id'] = None
    cap = limit(data, pid, 2)
    def said():
        found = [f['cause'] for f in finding_observations(evaluate(data)) if f['code'] == 'QUOTA_BELOW_MINIMUM' and f['person_id'] == pid]
        return [(c['code'], c['possible']) for c in found]
    assert said() == [('maximum_below_minimum', 1)]
    scope = copy.deepcopy(cap['definition']['scope'])
    for narrower in ({'service_id': data['shifts'][0]['service_ids'][0]}, {'weekdays': [0, 1, 2]}, {'start_time': '06:00', 'end_time': '20:00'},
                     {'conditions': {'conditions': [{'field': 'service_ids', 'op': 'any', 'values': data['shifts'][0]['service_ids']}]}}):
        cap['definition']['scope'] = {**copy.deepcopy(scope), **narrower}
        assert said() == [('capacity_short', 1)], narrower


@pytest.mark.parametrize('starts_on, free', [('2026-10-11', True), ('2026-10-10', False)])
def test_whoever_joins_during_a_night_is_not_counted_for_it(cause_data, starts_on, free):
    data, pid = cause_data
    sessions(data, '2026-10-10')
    data['shifts'][0].update(start='2026-10-10T20:00:00+02:00', end='2026-10-11T08:00:00+02:00')
    quota(data, pid)
    limit(data, pid, 0, scope=in_programme(data, pid, starts_on, None))
    assert cause_of(data)[0]['code'] == ('unfilled' if free else 'maximum_below_minimum') and feasible(data) == free


@pytest.mark.parametrize('ends_on, helps', [('2026-10-11', True), ('2026-10-20', False)])
def test_a_later_period_without_a_working_day_leaves_a_night_that_outlasts_the_scope_free(cause_data, ends_on, helps):
    """The second period holds only the closed Friday and Saturday, so there the maximum counts only duties that are the
    person's own to their end. A Saturday night that outlasts the programme would help, so sessions are asked for."""
    data, pid = cause_data
    data['department'] = {'id': data['workspace']['department_id'], 'operating_calendar_id': None, 'weekend_days': [4, 5]}
    sessions(data, '2026-10-05')
    quota(data, pid, amount=2)
    limit(data, pid, 1, scope=in_programme(data, pid, '2020-01-01', ends_on), window_alignment='fixed', window_days=5,
          proration_bounds='maximum', proration_basis='department_days')
    [first, last] = [row for row in evaluate(data)['quota_report']['rows'] if row['comparison'] == 'maximum']
    assert (first['amount'], last['amount'], last['proration']['status']) == (1, 0, 'zero')
    assert cause_of(data)[0]['code'] == ('capacity_short' if helps else 'maximum_below_minimum')
    night = {**copy.deepcopy(data['shifts'][0]), 'id': uid('night'), 'start': '2026-10-10T20:00:00+02:00', 'end': '2026-10-11T08:00:00+02:00'}
    data['shifts'].append(night)
    data['focus_ids'].append(night['id'])
    assert feasible(data) == helps


def test_the_tightest_maximum_is_named(cause_data):
    data, pid = cause_data
    sessions(data, *DAYS)
    quota(data, pid, amount=4)
    limit(data, pid, 3)
    limit(data, pid, 1, name='Stricter cap', row=4)
    cause, _ = cause_of(data)
    assert cause['maximum']['text'] == 'At least 4 here, at most 1 from Stricter cap, line 5'


def test_a_personal_record_is_not_shown_as_a_rule(cause_data):
    data, pid = cause_data
    sessions(data, *DAYS)
    quota(data, pid, amount=2)
    limit(data, pid, 0, name='Private reason')['_fact_source'] = True
    cause, hints = cause_of(data)
    assert cause['maximum']['text'] == 'At least 2 here, none allowed by a personal record'
    assert all(cause['maximum'][key] is None for key in ('rule_id', 'rule_name', 'line', 'line_id', 'slot'))
    assert len(hints) == 1 and 'Private reason' not in str((cause, hints))


def test_the_same_is_said_before_the_search_and_the_search_relaxes_nothing(cause_data):
    data, pid = cause_data
    sessions(data, *DAYS)
    minimum, maximum = quota(data, pid, amount=2), limit(data, pid, 1)
    [row] = quota_shortfalls(data)
    ReadinessShortfall.model_validate(row)
    assert (row['code'], row['rule_ids'], row['required'], row['possible']) == ('MINIMUM_ABOVE_MAXIMUM', [minimum['id']], 2, 1)
    assert row['maximum'] == cause_of(data)[0]['maximum']
    result = generate(data, time_budget_seconds=10, workers=1, feasibility_only=True, deterministic=True)
    assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
    # A rule check has no progress to show. A run says it while it prepares.
    run = generate(data, time_budget_seconds=10, workers=1, deterministic=True)
    assert run['solver_status'] == 'INFEASIBLE'
    [issue] = [i for i in run['precheck_issues'] if i['code'] == 'MINIMUM_ABOVE_MAXIMUM']
    assert issue['classification'] == 'blocking'
    assert issue['samples'] == [{'person_id': pid, 'rule_id': minimum['id'], 'maximum_rule_id': maximum['id']}]


def test_no_shortfall_is_claimed_where_the_search_finds_a_rota(cause_data):
    data, pid = cause_data
    sessions(data, *DAYS)
    quota(data, pid, amount=3)
    limit(data, pid, 1, starts_on='2026-10-07', ends_on='2026-10-14')
    assert quota_shortfalls(data) == []
    result = generate(data, time_budget_seconds=10, workers=1, feasibility_only=True, deterministic=True)
    assert result['solver_status'] in {'OPTIMAL', 'FEASIBLE'}


def weekly_rule(h, *lines, starts=DAYS):
    rule = approve(h, propose(h, 'duties_per_week', list(lines))['record'])
    w = h.workspace('Minimum and maximum', '2026-10-04', '2026-10-11')
    for day in starts:
        w = h.shift(w, start=f'{day}T08:00:00+02:00', end=f'{day}T12:00:00+02:00', people=[])['workspace']
    return rule, h.snapshot(w), w


@BOTH_DATABASES
@pytest.mark.parametrize('least, most', [(2, 0), (3, 2)])
def test_a_group_minimum_and_one_persons_maximum_in_one_rule(h, least, most):
    who, other = h.seed['people'][:2]
    everyone, own = line(numbers={'min': {'value': least}}), line(who=person(who), numbers={'max': {'value': most}})
    rule, data, w = weekly_rule(h, everyone, own)
    checked = evaluate(data)
    below = {f['person_id']: f for f in finding_observations(checked) if f['code'] == 'QUOTA_BELOW_MINIMUM'}
    cause = below[who]['cause']
    FindingCause.model_validate(cause)
    for hint in below[who]['fix_hints']:
        FindingFixHint.model_validate(hint)
    assert (cause['code'], cause['possible']) == ('maximum_below_minimum', most)
    assert cause['maximum']['text'] == f"At least {least} here, {'at most 2 from' if most else 'none allowed by'} line 2"
    assert (cause['maximum']['rule_id'], cause['maximum']['line_id']) == (rule['id'], own['id'])
    assert 'maximum' not in below[other]['cause']
    # The Fix list says it once for this person and leads to each line.
    [card] = [c for c in rota_summary(with_fix_list_context(checked, data), data['shifts'])['fix_list']['causes']
              if c['person_ids'] == [who]]
    assert card['sentence'].rstrip('.') == cause['maximum']['text']
    assert card['action']['kind'] == 'open_line'
    assert {(row['line_id'], row['comparison']) for row in card['rule_lines']} == {
        (everyone['id'], 'minimum'), (own['id'], 'maximum')}


@BOTH_DATABASES
def test_readiness_says_it_before_auto_schedule(h):
    who = h.seed['people'][0]
    everyone, own = line(numbers={'min': {'value': 2}}), line(who=person(who), numbers={'max': {'value': 0}})
    _, _, w = weekly_rule(h, everyone, own)
    [row] = [r for r in post(h, w, 'readiness')['shortfalls'] if r['person_ids'] == [who]]
    assert (row['code'], row['maximum']['text']) == ('MINIMUM_ABOVE_MAXIMUM', 'At least 2 here, none allowed by line 2')


def excluded_rotation(data, pid, starts_on, ends_on, *, kind):
    """Put `pid` on a rotation excluded either by being away from the department or by the minimum's scope."""
    department = data['workspace']['department_id']
    cohort, rotation_type = uid('excluded-cohort'), uid('excluded-rotation-type')
    data.setdefault('cohorts', {})[cohort] = {
        'id': cohort, 'name': 'Synthetic cohort', 'revision': 1, 'active': True,
        'starts_on': '2020-01-01', 'ends_on': None, 'department_id': department, 'programme_id': None,
    }
    data.setdefault('rotation_types', {})[rotation_type] = {
        'id': rotation_type, 'name': 'Synthetic excluded rotation', 'revision': 1, 'active': True,
        'starts_on': '2020-01-01', 'ends_on': None, 'department_id': department,
    }
    data['rotations'].append({
        'id': uid(f'excluded-rotation-{kind}-{starts_on}'), 'person_id': pid,
        'department_id': department, 'cohort_id': cohort,
        'rotation_type_id': rotation_type, 'service_id': data['shifts'][0]['service_ids'][0],
        'starts_on': starts_on, 'ends_on': ends_on, 'department_available': kind != 'away',
    })
    return {'conditions': {'conditions': [{'field': 'rotation_type_ids', 'op': 'none', 'values': [rotation_type]}]}} if kind == 'scope_excluded' else None


@pytest.mark.parametrize('kind', ['away', 'scope_excluded'])
def test_a_minimum_that_does_not_count_for_an_excluded_rotation_is_not_named(cause_data, kind):
    """Whole period excluded: no QUOTA_BELOW_MINIMUM, so nothing stands against anything."""
    data, pid = cause_data
    sessions(data, *DAYS)
    scope = excluded_rotation(data, pid, '2026-10-04', '2026-10-11', kind=kind)
    quota(data, pid, amount=4, scope=scope)
    limit(data, pid, 0)
    checked = evaluate(data)
    assert not any(f['code'] == 'QUOTA_BELOW_MINIMUM' for f in finding_observations(checked))
    assert quota_shortfalls(data) == []
    assert feasible(data)


@pytest.mark.parametrize('kind', ['away', 'scope_excluded'])
def test_a_partly_excluded_week_names_the_reduced_minimum(cause_data, kind):
    """The sentence carries the prorated number, not the configured one."""
    data, pid = cause_data
    sessions(data, '2026-10-04', '2026-10-05', '2026-10-06', '2026-10-07')
    # Sun–Mon (2 of 5 working days) remain in scope; 4 prorates up to 2.
    scope = excluded_rotation(data, pid, '2026-10-06', '2026-10-11', kind=kind)
    quota(data, pid, amount=4, scope=scope)
    cap = limit(data, pid, 1)
    cause, _ = cause_of(data)
    assert (cause['code'], cause['required'], cause['possible']) == ('maximum_below_minimum', 2, 1)
    assert cause['maximum']['text'] == 'At least 2 here, at most 1 from Weekly cap, line 1'
    [row] = quota_shortfalls(data)
    assert (row['code'], row['required'], row['possible']) == ('MINIMUM_ABOVE_MAXIMUM', 2, 1)
    assert row['maximum']['text'] == 'At least 2 here, at most 1 from Weekly cap, line 1'
    assert not feasible(data)
    # A cap of 2 is below the configured 4, yet meets the prorated minimum of 2.
    cap['definition']['rule']['amount'] = 2
    assert 'maximum' not in cause_of(data)[0]
    assert quota_shortfalls(data) == []
    assert feasible(data)


def _two_role_setup(data, pid, *, changed, counts):
    """Supervising skill holder vs. plain staff on a supervised duty, with today's safety lists ahead of the draft."""
    from .test_finding_causes import type_definition

    shift = data['shifts'][0]
    skilled = next(p for p in data['people'] if p != pid)
    skill = next(iter(data['capabilities']))
    rank = uid('two-role-unused-rank')
    data['categories'][rank] = {**copy.deepcopy(next(iter(data['categories'].values()))), 'id': rank, 'name': 'Unused rank'}
    type_definition(data, supervision={'capability_id': skill, 'trainee_category_ids': [rank], 'trainees_per_supervisor': 2})
    data['grants'] = [{'id': uid('two-role-grant'), 'person_id': skilled, 'capability_id': skill, 'service_id': None,
                       'department_id': data['workspace']['department_id'], 'starts_on': '2020-01-01', 'ends_on': None, 'revision': 1}]
    today = copy.deepcopy(data['capabilities'])
    if changed:  # the skill began to count after the draft was opened
        data['capabilities'][skill]['starts_on'] = '2027-01-01'
        data.pop('_duty_capabilities', None)
    row = quota(data, pid, participation=[counts])
    row['definition']['scope'].pop('person_id', None)
    row['definition']['scope']['_current_safety_scope'] = True
    data['_current_safety_scope_inputs'] = {'capabilities': today, 'categories': copy.deepcopy(data['categories'])}
    return shift, row, skilled


@pytest.mark.parametrize('counts', ['staff', 'supervisor'])
@pytest.mark.parametrize('changed', [False, True])
@pytest.mark.parametrize('first', ['skilled', 'plain'])
def test_shared_offers_and_finding_causes_keep_two_different_roles_apart_in_both_orders(cause_data, monkeypatch, changed, counts, first):
    """People with different roles on one duty (supervisor vs. staff) share the #5558 offers table without cross-person
    poisoning in either evaluation order, matching fresh quota_opportunity, evaluate, and finding_observations (#5497 x #4684)."""
    from packages.domain import quotas
    from packages.domain.quota_capacity import DutyCapacity
    from packages.domain.time import aware

    data, pid = cause_data
    shift, row, skilled = _two_role_setup(data, pid, changed=changed, counts=counts)
    window = aware('2026-10-04T00:00:00+02:00'), aware('2026-10-11T00:00:00+02:00')
    order = [skilled, pid] if first == 'skilled' else [pid, skilled]
    capacity = DutyCapacity(data)
    shared = {p: bool(capacity.opportunity(row, p, shift, *window)) for p in order}
    fresh = {p: bool(quotas.quota_opportunity(capacity.data, row, p, shift, *window, subject=p, can_lead=capacity.can_lead))
             for p in order}
    placed = {}
    for p in order:
        there = copy.deepcopy(data)
        s = there['shifts'][0]
        s['participants'] = [{'id': 'seat', 'person_id': p, 'start': s['start'], 'end': s['end'], 'participation': 'staff',
                              'source': 'auto_schedule', 'overtime': False, 'team_lead': False}]
        placed[p] = not any(f['code'] == 'QUOTA_BELOW_MINIMUM' and f['person_id'] == p for f in evaluate(there)['findings'])
    expected = {skilled: counts == 'supervisor', pid: counts == 'staff'}
    assert shared == fresh == placed == expected

    told = lambda: sorted((f['person_id'], f['cause']['code'], f['cause']['possible'])
                          for f in finding_observations(evaluate(copy.deepcopy(data))) if f['code'] == 'QUOTA_BELOW_MINIMUM')
    with_offers = told()
    real = quotas.quota_opportunity
    monkeypatch.setattr(quotas, 'quota_opportunity', lambda *a, offers=None, **k: real(*a, **k))
    assert with_offers == told()


@pytest.mark.parametrize('changed', [False, True])
def test_two_different_roles_solvable_rota_has_no_false_shortfall_in_readiness_or_findings(cause_data, monkeypatch, changed):
    """A solvable rota with supervised duties for plain staff and an unsupervised duty for the supervisor reports the
    same findings, causes, readiness shortfalls (none), and CP-SAT feasibility with or without shared offers."""
    from packages.domain import quotas
    from packages.domain.cp_sat import generate

    data, pid = cause_data
    first, _, skilled = _two_role_setup(data, pid, changed=changed, counts='staff')
    first['participants'] = []
    plain = [p for p in data['people'] if p != skilled]
    shifts = []
    for n in range(len(plain) + 1):
        s = copy.deepcopy(first)
        s.update(id=uid(f'two-role-shift-{n}'), start=f'2026-10-{5 + n:02d}T08:00:00+02:00',
                 end=f'2026-10-{5 + n:02d}T12:00:00+02:00')
        shifts.append(s)
    last, kind, clinic = shifts[-1], uid('two-role-unsupervised'), uid('two-role-clinic')
    data['services'][clinic] = {**copy.deepcopy(data['services'][first['service_ids'][0]]), 'id': clinic, 'name': 'Second clinic'}
    data['types'][kind] = {**copy.deepcopy(data['types'][first['assignment_type_id']]), 'id': kind, 'name': 'Unsupervised'}
    data['types'][kind]['definition']['supervision'] = None
    last.update(assignment_type_id=kind, service_ids=[clinic], type_snapshot=copy.deepcopy(data['types'][kind]))
    open_to = next(r for r in data['eligibilities'] if r['person_id'] == skilled)
    data['eligibilities'].append({**copy.deepcopy(open_to), 'id': uid('two-role-elig'), 'service_id': clinic,
                                  **({'assignment_type_id': None} if 'assignment_type_id' in open_to else {})})
    data['shifts'], data['focus_ids'] = shifts, [s['id'] for s in shifts]

    def observe():
        found = evaluate(copy.deepcopy(data))
        causes = sorted((f['person_id'] == skilled, f['cause']['code'], f['cause']['possible'])
                        for f in finding_observations(found) if f['code'] == 'QUOTA_BELOW_MINIMUM')
        short = sorted((r['person_ids'][0] == skilled, r['code'], r['required'], r['possible'])
                       for r in quota_shortfalls(copy.deepcopy(data)))
        run = generate(copy.deepcopy(data), time_budget_seconds=10, workers=1, feasibility_only=True, deterministic=True)
        return (sorted((f['code'], f['severity'], f.get('person_id') or '') for f in found['findings']),
                causes, short, (run.get('status'), run.get('solver_status')))

    shared = observe()
    real = quotas.quota_opportunity
    monkeypatch.setattr(quotas, 'quota_opportunity', lambda *a, offers=None, **k: real(*a, **k))
    assert shared == observe()
    assert all(row == (False, 'unfilled', len(plain)) for row in shared[1] if not row[0]), shared[1]
    assert shared[2] == []
    assert shared[3] == ('candidate_feasible', 'FEASIBLE')


def test_grouped_three_way_overlap_keeps_every_pair(cause_data):
    data, pid = cause_data
    sessions(data, '2026-10-05', '2026-10-06', '2026-10-07')
    first, second, third = data['shifts']
    first.update(start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00')
    second.update(start='2026-10-05T10:00:00+02:00', end='2026-10-05T14:00:00+02:00')
    third.update(start='2026-10-05T10:00:00+02:00', end='2026-10-05T15:00:00+02:00')
    for shift in (first, second, third):
        booked(data, pid, shift, locked=True)
    third['participants'][0]['override_reason'] = 'Synthetic typed reason'
    checked = evaluate(data)
    overlap = next(f for f in checked['findings'] if f['code'] == 'TIME_OVERLAP')
    from packages.domain.overlap import overlap_pair_keys
    assert {(first['id'], pid), (second['id'], pid), (third['id'], pid)} <= overlap_pair_keys(overlap)
