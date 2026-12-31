"""A kept place with a typed reason is left out of a limit by the check, CP-SAT and the basic scheduler alike (#4934).

One person must take every open session, so the check of the rota filled in by hand says whether a schedule exists.
Each session is written as one letter: K kept, R kept with a reason, O open, '.' no session.
"""
import copy
from datetime import datetime, timedelta, timezone

import pytest
from ortools.sat.python import cp_model

from packages.contracts.schemas import NEVER_OVERRIDDEN
from packages.domain import cp_sat, generation
from packages.domain.cp_sat_quotas import add_quotas
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations
from tests.rota_strategies import DEPARTMENT, ROOM, participant, policy, snapshot, uid

REASON = 'Synthetic reviewed reason'
P0, P1, SUPERVISOR = uid('p0'), uid('p1'), uid('p2')
ELSEWHERE, TRAINEE, SKILL = uid('second-room'), uid('trainee-rank'), uid('skill')
MONDAY = datetime(2027, 6, 14, tzinfo=timezone.utc)
SCHEDULERS = {'cp-sat': cp_sat.generate, 'basic': generation.generate}

SAME_DAY = [(0, 6), (0, 10), (0, 14), (0, 18)]
DAYS = [(0, 8), (1, 8), (2, 8), (3, 8)]
SATURDAYS = [(5, 8), (12, 8), (19, 8), (26, 8)]
QUOTA = {'kind': 'block_quota', 'starts_on': '2027-06-01', 'ends_on': '2027-08-01', 'comparison': 'maximum'}
LIMITS = {  # Sessions last three hours, so three hours are one session.
    'duties a day': ({'kind': 'max_duties', 'maximum': 1, 'window': 'day'}, SAME_DAY),
    'duties a week': ({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, DAYS),
    'duties in rolling days': ({'kind': 'max_duties', 'maximum': 1, 'window': 'rolling', 'window_days': 7}, DAYS),
    'duties each weekday': ({'kind': 'max_duties', 'maximum': 1, 'window': 'week', 'group_by': 'weekday'}, SAME_DAY),
    'duties with a supervisor': ({'kind': 'max_duties', 'maximum': 1, 'window': 'week', 'group_by': 'supervisor'}, DAYS),
    'hours a week': ({'kind': 'max_hours', 'hours': 3, 'window': 'week'}, DAYS),
    'days in a row': ({'kind': 'max_consecutive_days', 'maximum': 1}, DAYS),
    'days in a row, overtime longer': ({'kind': 'max_consecutive_days', 'maximum': 1, 'overtime_extension_days': 1}, DAYS),
    'weekends in a row': ({'kind': 'max_consecutive_weekends', 'maximum': 1, 'weekend_start': 5, 'weekend_days': 2}, SATURDAYS),
    'duty quota': ({**QUOTA, 'metric': 'duties', 'amount': 1}, DAYS),
    'hours quota': ({**QUOTA, 'metric': 'scheduled_hours', 'amount': 3}, DAYS),
    'weekend quota': ({**QUOTA, 'metric': 'weekends', 'amount': 1}, SATURDAYS),
}
PATTERNS = ['RO..', 'RRO.', 'KRO.', 'RROO', 'ORRO', 'KO..']


def rota(pattern, slots, rules, *, supervised=False, cover=1):
    """One kept or open session for each letter. Only P0 may work, and with `supervised` one kept supervisor beside them."""
    data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 3, 'duties': [[0, 'day'] for _ in pattern],
                     'rules': [], 'leave': [], 'cover': {'day': [cover, cover]}, 'placed': []})
    data['workspace']['ends_on'] = '2027-07-14'
    data['quota_context'] = {'start': '2027-01-01T00:00:00+00:00', 'end': '2027-12-31T00:00:00+00:00', 'complete': True,
                             'publications': []}
    data['policies'] = rules
    workers = {P0, SUPERVISOR} if supervised else {P0}
    data['eligibilities'] = [row for row in data['eligibilities'] if row['person_id'] in workers]
    for shift, letter, (day, hour) in zip(data['shifts'], pattern, slots):
        start = MONDAY + timedelta(days=day, hours=hour)
        shift.update(start=start.isoformat(), end=(start + timedelta(hours=3)).isoformat())
        if letter in 'KR':
            shift['participants'] = [place(shift, P0, REASON if letter == 'R' else None, SUPERVISOR if supervised else None)]
        if supervised:
            shift['participants'].append(place(shift, SUPERVISOR))
    data['shifts'] = [shift for shift, letter in zip(data['shifts'], pattern) if letter != '.']
    data['focus_ids'] = [shift['id'] for shift in data['shifts']]
    if supervised:
        with_supervision(data)
    return data


def with_supervision(data):
    since = {'starts_on': '2020-01-01', 'ends_on': None, 'active': True}
    data['capabilities'][SKILL] = {'id': SKILL, 'name': 'Synthetic skill', **since}
    data['categories'][TRAINEE] = {'id': TRAINEE, 'name': 'Synthetic trainee rank', **since}
    next(row for row in data['memberships'] if row['person_id'] == P0)['category_id'] = TRAINEE
    data['grants'] = [{'id': uid('grant'), 'person_id': SUPERVISOR, 'department_id': DEPARTMENT, 'capability_id': SKILL,
                       'service_id': None, 'starts_on': '2020-01-01', 'ends_on': None, 'revoked': False}]
    setup = {'trainee_category_ids': [TRAINEE], 'capability_id': SKILL, 'trainees_per_supervisor': 2, 'require_pairing': False}
    for definition in [*(row['definition'] for row in data['types'].values()),
                       *(row['type_snapshot']['definition'] for row in data['shifts'])]:
        definition['supervision'] = dict(setup)
        definition['requirements'][0].update(minimum=2, maximum=2)


def place(shift, person, reason=None, supervisor=None):
    row = participant(shift['id'], person, shift['start'], shift['end'])
    return {**row, 'participation': 'trainee' if supervisor else 'staff', 'override_reason': reason,
            'supervisor_person_id': supervisor}


def limit(rule, *, exception=True, name='limit', scope=None):
    return policy(name, rule, scope, exception_allowed=exception)


def filled(data, supervised=False):
    """Every open session given to P0, without a reason."""
    data = copy.deepcopy(data)
    for shift in data['shifts']:
        if all(p['person_id'] != P0 for p in shift['participants']):
            shift['participants'].append(place(shift, P0, None, SUPERVISOR if supervised else None))
    return data


def errors(data):
    return sorted({f['code'] for f in finding_observations(evaluate(copy.deepcopy(data))) if f['severity'] == 'error'})


def solve(name, data):
    """The scheduler's status and the codes the check still reports on its rota."""
    before = copy.deepcopy(data)
    result = SCHEDULERS[name](data, 5, deterministic=True)
    assert data == before, 'The scheduler changed the snapshot of its caller'
    assert result['removals'] == [], result
    after = copy.deepcopy(data)
    for shift in after['shifts']:
        shift['participants'] += [row['participant'] for row in result['additions'] if row['shift_id'] == shift['id']]
    assert all(not row['participant'].get('override_reason') for row in result['additions'])
    return result['status'], errors(after)


def both_agree(data, *, possible, supervised=False):
    """The check of the filled rota, CP-SAT and the basic scheduler give the same answer."""
    assert not (set(errors(data)) - {'COVERAGE_GAP'}), 'The kept places alone already break a rule'
    assert (errors(filled(data, supervised)) == []) is possible, errors(filled(data, supervised))
    for name in SCHEDULERS:
        status, left = solve(name, data)
        assert (status == 'candidate_feasible') is possible, (name, status)
        if possible:
            assert left == [], name
        else:
            assert not set(left) - {'COVERAGE_GAP'}, (name, left)
    if not possible:
        assert solve('cp-sat', data)[0] == 'requirements_conflict'


@pytest.mark.parametrize('name', LIMITS)
def test_check_and_both_schedulers_count_kept_reasons_the_same_way(name):
    rule, slots = LIMITS[name]
    supervised = rule.get('group_by') == 'supervisor'
    answers = {}
    for pattern in PATTERNS:
        data = rota(pattern, slots, [limit(rule, scope={'person_id': P0})], supervised=supervised)
        answers[pattern] = errors(filled(data, supervised)) == []
        both_agree(data, possible=answers[pattern], supervised=supervised)
    # One new session fits beside kept places with a reason. A second new one, or a kept one without a reason, does not.
    assert answers['RO..'] and answers['RRO.'], answers
    if name == 'weekends in a row':  # The check judges each pair of weekends, and here every pair holds a reasoned one.
        assert answers['KRO.'] and answers['ORRO'] and not answers['RROO'], answers
    else:
        assert not any(answers[p] for p in ('KRO.', 'RROO', 'ORRO')), answers
    assert not answers['KO..'], answers


def test_a_reason_on_either_side_answers_for_travel_time():
    """Half an hour between two places where the rule asks for one hour."""
    slots = [(0, 6), (0, 9.5), (0, 13), (0, 16.5)]
    rule = {'kind': 'travel_buffer', 'from_location_id': ROOM, 'to_location_id': ELSEWHERE, 'minutes': 60}
    for pattern, possible in {'RO..': True, 'KO..': False, 'KRO.': True, 'ROOO': False, 'OR..': True}.items():
        data = rota(pattern, slots, [limit(rule)])
        data['locations'][ELSEWHERE] = {**data['locations'][ROOM], 'id': ELSEWHERE, 'name': 'Second synthetic room'}
        for index, shift in enumerate(data['shifts']):
            shift['location_id'] = (ROOM, ELSEWHERE)[index % 2]
        both_agree(data, possible=possible)


def test_two_kept_evenings_of_one_day_no_longer_stop_the_run():
    """The example of #4934: one of the two has a reason, and another day still needs somebody."""
    data = rota('KRO', [(0, 14), (0, 18), (1, 18)], [limit({'kind': 'max_duties', 'maximum': 1, 'window': 'day'})])
    both_agree(data, possible=True)


def test_a_reasoned_place_does_not_prove_a_minimum_out_of_reach():
    """The early proof of a workload shortfall spends the day's limit in the same way."""
    data = rota('RO', SAME_DAY, [limit(LIMITS['duties a day'][0]), limit(
        {**QUOTA, 'metric': 'duties', 'amount': 2, 'comparison': 'minimum'}, name='minimum', scope={'person_id': P0})])
    for shift in data['shifts']:  # Only the workload minimum asks for the second session.
        shift['type_snapshot']['definition']['requirements'][0]['minimum'] = 0
    result = cp_sat.generate(data, 5, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    assert [row['participant']['person_id'] for row in result['additions']] == [P0]
    assert not [row for row in result.get('diagnostics') or [] if row['code'] == 'QUOTA_STRUCTURAL_SHORTFALL']


# What a reason must never do.

@pytest.mark.parametrize('owner, possible', [(P0, True), (P1, False)], ids=['own reason', "colleague's reason"])
def test_a_colleagues_reason_on_the_same_duty_excuses_nobody_else(owner, possible):
    data = rota('KO', SAME_DAY, [limit(LIMITS['duties a day'][0])])
    shared = data['shifts'][0]
    shared['type_snapshot']['definition']['requirements'][0].update(minimum=2, maximum=2)
    data['eligibilities'].append({**data['eligibilities'][0], 'id': uid('eligible-colleague'), 'person_id': P1})
    shared['participants'].append(place(shared, P1))
    next(p for p in shared['participants'] if p['person_id'] == owner)['override_reason'] = REASON
    # The colleague cannot take the open session either.
    data['availability'].append({'id': uid('leave'), 'person_id': P1, 'kind': 'approved_leave',
                                 'start': data['shifts'][1]['start'], 'end': data['shifts'][1]['end']})
    both_agree(data, possible=possible)


@pytest.mark.parametrize('name', LIMITS)
def test_a_new_place_always_counts(name):
    """Two new places on top of reasoned ones are one too many, in whatever order they stand."""
    rule, slots = LIMITS[name]
    supervised = rule.get('group_by') == 'supervisor'
    for pattern in ('RROO', 'ROO.'):
        both_agree(rota(pattern, slots, [limit(rule, scope={'person_id': P0})], supervised=supervised),
                   possible=False, supervised=supervised)


@pytest.mark.parametrize('name', ['duty quota', 'hours quota', 'weekend quota'])
def test_a_new_place_counts_in_a_quota_even_with_a_reason(name):
    """Auto-schedule builds its new places without a reason, so this asks the quota model itself: kept work alone is left out."""
    rule, slots = LIMITS[name]
    data = rota('ROO.', slots, [limit(rule, scope={'person_id': P0})])
    model, new, rows = cp_model.CpModel(), [], []
    for shift in data['shifts']:
        kept = bool(shift['participants'])
        choice = model.new_constant(1) if kept else model.new_bool_var(shift['id'])
        if not kept:
            new.append(choice)
        rows.append((shift, place(shift, P0, REASON), aware(shift['start']), aware(shift['end']), choice))
    assert add_quotas(model, data, {P0: rows}, None) == []
    model.maximize(sum(new))
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    assert solver.solve(model) == cp_model.OPTIMAL
    assert sum(solver.value(choice) for choice in new) == 1, 'The limit is one: the kept place is left out, both new ones count'


@pytest.mark.parametrize('name', ['days in a row', 'days in a row, overtime longer', 'weekends in a row'])
def test_a_new_place_on_a_reasoned_day_makes_that_day_count_again(name):
    """The third session adds no day to the run, but its day then holds work without a reason."""
    rule, slots = LIMITS[name]
    first, second = slots[:2]
    later_first, later_second = (first[0], 13), (second[0], 13)
    for pattern, times, possible in (('KRO', [first, second, later_second], False),
                                     ('RRO', [first, second, later_second], True),
                                     ('RORO', [first, later_first, second, later_second], False)):
        both_agree(rota(pattern, times, [limit(rule)]), possible=possible)


@pytest.mark.parametrize('name', ['days in a row', 'days in a row, overtime longer', 'weekends in a row', 'weekend quota'])
def test_an_ordinary_kept_duty_beside_a_reasoned_one_still_counts_its_day(name):
    """A day (or weekend) is left out only when every kept duty on it has a reason. Then the next one is free for new work."""
    rule, slots = LIMITS[name]
    first, second = slots[:2]
    times = [first, (first[0], 13), second]
    for pattern, possible in (('KRO', False), ('RKO', False), ('RRO', True)):
        both_agree(rota(pattern, times, [limit(rule)]), possible=possible)


@pytest.mark.parametrize('name', LIMITS)
def test_a_rule_without_exceptions_ignores_the_reason(name):
    rule, slots = LIMITS[name]
    supervised = rule.get('group_by') == 'supervisor'
    both_agree(rota('RO..', slots, [limit(rule, exception=False, scope={'person_id': P0})], supervised=supervised),
               possible=False, supervised=supervised)


def forged(rule):
    """A stored safety rule that claims to allow exceptions."""
    row = limit({'kind': 'max_duties', 'maximum': 1, 'window': 'day'}, name='forged')
    return {**row, 'kind': rule['kind'], 'definition': {**row['definition'], 'rule': rule}}


@pytest.mark.parametrize('rule', [
    {'kind': 'min_rest', 'hours': 24},
    {'kind': 'forbidden_transition', 'from_type_ids': [uid('day')], 'to_type_ids': [uid('day')], 'overtime_only': False},
], ids=lambda rule: rule['kind'])
def test_a_reason_never_excuses_a_safety_rule(rule):
    both_agree(rota('RO', DAYS, [forged(rule)]), possible=False)


def test_the_shared_test_of_a_kept_reason():
    """One function decides for the check and for CP-SAT."""
    from packages.domain.assignment_override import limit_excuse
    rule = limit(LIMITS['duties a day'][0])
    data, mine = {'policies': [rule]}, {'person_id': P0, 'override_reason': REASON}
    excused = limit_excuse(data, rule, 'MAX_DUTIES')
    assert excused('d0', mine) is True
    assert excused('d0', mine, kept=False) is False
    for reason in (None, '', ' x '):
        assert excused('d0', {**mine, 'override_reason': reason}) is False
    assert limit_excuse(data, rule, 'MAX_DUTIES', {('d0', P0)})('d0', mine) is False  # it overlaps another duty
    closed = limit(LIMITS['duties a day'][0], exception=False)
    assert limit_excuse({'policies': [closed]}, closed, 'MAX_DUTIES')('d0', mine) is False
    advice = {**rule, 'definition': {**rule['definition'], 'severity': 'advisory'}}
    assert limit_excuse({'policies': [advice]}, advice, 'MAX_DUTIES')('d0', mine) is False
    for kind in sorted(NEVER_OVERRIDDEN):
        safety = forged({'kind': kind})
        assert limit_excuse({'policies': [safety]}, safety, 'MAX_DUTIES')('d0', mine) is False, kind


def test_weekend_override_groups_by_actual_weekend_days_not_iso_week():
    """Issue #4538: weekday work in the same ISO week does not cancel a weekend override, and custom weekends stay unified."""
    # 1. Sat-Sun weekend: kept Sat1, kept Wed2 (weekday!), reasoned Sat2 -> Wed2 must NOT block Sat2's override.
    sat_sun = {'kind': 'max_consecutive_weekends', 'maximum': 1, 'weekend_start': 5, 'weekend_days': 2}
    # MONDAY = 2027-06-14 (Mon): day 5 = Sat 19, day 9 = Wed 23 (same ISO week as Sat 26), day 12 = Sat 26, day 19 = Sat 3 Jul.
    data_weekday = rota('KKRO', [(5, 8), (9, 8), (12, 8), (19, 8)], [limit(sat_sun, scope={'person_id': P0})])
    both_agree(data_weekday, possible=True)

    # 2. Custom Sun-Mon weekend (weekend_start=6, weekend_days=2) spans two ISO weeks (Sun is week W, Mon is week W+1).
    # Kept Sun1 (day 6), reasoned Sun2 (day 13), kept Mon2 (day 14) -> weekend 2 still has unreasoned Mon2, so NOT excused!
    sun_mon = {'kind': 'max_consecutive_weekends', 'maximum': 1, 'weekend_start': 6, 'weekend_days': 2}
    data_split_err = rota('KRK', [(6, 8), (13, 8), (14, 8)], [limit(sun_mon, scope={'person_id': P0})])
    assert errors(data_split_err) == ['CONSECUTIVE_WEEKENDS']

    # Adding an open shift on Mon2 beside reasoned Sun2 ends the weekend 2 override, so Sun1 + Sun2(R) + Mon2(O) is blocked.
    data_split_open = rota('KRO', [(6, 8), (13, 8), (14, 8)], [limit(sun_mon, scope={'person_id': P0})])
    both_agree(data_split_open, possible=False)

    # When both Sun2 and Mon2 are reasoned, weekend 2 IS excused and Sun3 (day 20) can be filled.
    data_both_reasoned = rota('KRRO', [(6, 8), (13, 8), (14, 8), (20, 8)], [limit(sun_mon, scope={'person_id': P0})])
    both_agree(data_both_reasoned, possible=True)

    # 3. Overnight shift starting Friday 20:00 -> Saturday 08:00 works Sat-Sun weekend; overriding it excuses that weekend
    # even when a regular Wednesday shift is in the same ISO week.
    data_overnight = rota('KKR', [(5, 8), (9, 8), (11, 20)], [limit(sat_sun, scope={'person_id': P0})])
    overnight = data_overnight['shifts'][2]
    overnight_start = MONDAY + timedelta(days=11, hours=20)
    overnight_end = overnight_start + timedelta(hours=12)
    overnight.update(start=overnight_start.isoformat(), end=overnight_end.isoformat())
    overnight['participants'][0].update(start=overnight_start.isoformat(), end=overnight_end.isoformat())
    assert errors(data_overnight) == []
