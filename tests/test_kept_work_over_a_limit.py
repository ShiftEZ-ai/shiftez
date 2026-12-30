"""Work a run keeps can be over a limit already. Auto-schedule leaves it as it is, adds nothing to that breach, names it, and
plans everybody else."""
import copy

import pytest

from packages.contracts.schemas import TypeDefinition
from packages.domain.cp_sat import generate
from packages.domain.validation import evaluate, finding_observations
from .test_finding_causes import cause_data, cause_snapshot, policy, uid  # noqa: F401 - pytest fixtures
from .test_rule_no_effect import line, one, rule

BLOCK = {'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-18', 'comparison': 'maximum'}
WEEKEND = {'weekend_start': 4, 'weekend_days': 2}
# the limit, the days (or day and hour) kept, a session that would join or worsen the breach, one that has nothing to do with it
LIMITS = {
    'weekends in a period': ({**BLOCK, 'metric': 'weekends', 'amount': 1, **WEEKEND}, [9, 16], (17, 13), (13, 8)),
    'duties in a period': ({**BLOCK, 'ends_on': '2026-10-11', 'metric': 'duties', 'amount': 1}, [5, 6], (7, 8), (13, 8)),
    'hours in a period': ({**BLOCK, 'ends_on': '2026-10-11', 'metric': 'scheduled_hours', 'amount': 6}, [5, 6], (7, 8), (13, 8)),
    'duties a week': ({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, [5, 6], (7, 8), (13, 8)),
    'hours a week': ({'kind': 'max_hours', 'hours': 6, 'window': 'week'}, [5, 6], (7, 8), (13, 8)),
    'days in a row': ({'kind': 'max_consecutive_days', 'maximum': 3}, [5, 6, 7, 8], (9, 8), (13, 8)),
    'days in a row, longer with overtime': ({'kind': 'max_consecutive_days', 'maximum': 3, 'overtime_extension_days': 2}, [5, 6, 7, 8], (9, 8), (13, 8)),
}


def rota(data, pid, kept, *still_open, locked=True):
    """One place in every session; the kept ones hold this person."""
    data['workspace']['ends_on'], first = '2026-10-18', copy.deepcopy(data['shifts'][0])
    definition = TypeDefinition.model_validate({**first['type_snapshot']['definition'], 'requirements': [{'minimum': 1, 'maximum': 1}]}).model_dump(mode='json')
    data['types'][first['assignment_type_id']]['definition'] = first['type_snapshot']['definition'] = definition
    data['shifts'][:] = []
    for n, (day, hour) in enumerate([(day, 8) for day in kept] + list(still_open)):
        times = {'start': f'2026-10-{day:02}T{hour:02}:00:00+02:00', 'end': f'2026-10-{day:02}T{hour + 4:02}:00:00+02:00'}
        shift = {**copy.deepcopy(first), **times, 'id': uid(f'session {n}'), 'participants': [], 'locked': locked and n < len(kept)}
        if n < len(kept):
            shift['participants'] = [{'id': uid(f'booking {n}'), 'person_id': pid, 'participation': 'staff', 'overtime': False, 'team_lead': False, **times}]
        data['shifts'].append(shift)
    data['focus_ids'][:] = [s['id'] for s in data['shifts']]


def planned(data, *, mode=None, **options):
    if mode:
        data['generation_options'] = {'mode': mode}
    frozen = copy.deepcopy(data)
    result = generate(data, time_budget_seconds=10, workers=1, deterministic=True, **options)
    assert data == frozen
    day = {s['id']: s['start'][8:10] for s in data['shifts']}
    return result, {day[a['shift_id']]: a['participant']['person_id'] for a in result['additions']}, [day[r['shift_id']] for r in result['removals']]


def breaches(validation):
    """What the check says of limits on a person, word for word."""
    return sorted(repr((f['code'], f['person_id'], f['start'], f['end'], f['message'], f['detail'])) for f in finding_observations(validation)
                  if f['severity'] == 'error' and f.get('person_id'))


@pytest.mark.parametrize('keeps', ['locked', 'locked, rebalance', 'kept'])
@pytest.mark.parametrize('name', LIMITS)
def test_the_breach_stays_as_it_is_and_everybody_else_is_planned(cause_data, name, keeps):
    data, pid = cause_data
    limit, kept, joining, apart = LIMITS[name]
    rota(data, pid, kept, joining, apart, locked=keeps != 'kept')
    policy(data, limit)
    before = breaches(evaluate(data))
    result, new, gone = planned(data, mode='rebalance' if 'rebalance' in keeps else None)
    assert result['status'] == 'candidate_with_gaps' and not gone
    assert set(new) == {f'{joining[0]:02}', f'{apart[0]:02}'} and new[f'{joining[0]:02}'] != pid
    assert before and breaches(result['validation']) == before


@pytest.mark.parametrize('name', LIMITS)
def test_with_nobody_else_only_the_session_that_joins_the_breach_stays_open(cause_data, name):
    data, pid = cause_data
    limit, kept, joining, apart = LIMITS[name]
    rota(data, pid, kept, joining, apart)
    policy(data, limit)
    data['availability'] += [{'id': uid('leave ' + p), 'person_id': p, 'kind': 'approved_leave', 'start': '2026-10-01T00:00:00+02:00',
                              'end': '2026-11-01T00:00:00+02:00'} for p in data['people'] if p != pid]
    before = breaches(evaluate(data))
    result, new, _ = planned(data, diagnostic_proposal=True)
    assert (result['status'], new) == ('candidate_with_gaps', {f'{apart[0]:02}': pid})
    left = [f['shift_id'] for f in finding_observations(result['validation']) if f['code'] == 'COVERAGE_GAP']
    assert left == [data['shifts'][len(kept)]['id']] and breaches(result['validation']) == before


def test_a_limit_that_replaces_another_at_a_clinic_behaves_alike(cause_data):
    """Everywhere three weekends a month, at this clinic one."""
    data, pid = cause_data
    rota(data, pid, [9, 16], (17, 13), (13, 8))
    month = {'measure': 'weekends', 'period': {'kind': 'calendar_month', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}}
    data['policies'].append(rule('workload_limit', [line('max', 3, **month), line('max', 1, where=one('service_ids', data['shifts'][0]['service_ids'][0]), **month)],
                                 data['workspace']['department_id']))
    before = breaches(evaluate(data))
    result, new, _ = planned(data)
    assert result['status'] == 'candidate_with_gaps' and set(new) == {'13', '17'} and new['17'] != pid
    assert before and breaches(result['validation']) == before


CHANGING = {name: limit for name, limit in LIMITS.items() if 'overtime' not in name}


@pytest.mark.parametrize('keeps', ['locked', 'kept'])
@pytest.mark.parametrize('by', ['a date', 'a rank'])
@pytest.mark.parametrize('name', CHANGING)
def test_a_breach_of_a_number_that_changes_stops_nobody_and_grows_nowhere(cause_data, name, by, keeps):
    """The person has another number from a day on: during the kept work, on the day of the session that joins it, or later; as low as
    everyone's, lower or higher. What is over stays as it is, and everybody else is planned."""
    original, pid = cause_data
    limit, kept, joining, apart = CHANGING[name]
    settings = {key: value for key, value in limit.items() if key not in ('kind', 'comparison', 'amount', 'maximum', 'hours')}
    number = next(limit[key] for key in ('amount', 'maximum', 'hours') if key in limit)
    seen = 0
    for day in (kept[-1], joining[0], joining[0] + 1):
        for later in (number, 1 if 'row' in name else 0, 10 * number):
            data = copy.deepcopy(original)
            rota(data, pid, kept, joining, apart, locked=keeps == 'locked')
            who, since = one('person_ids', pid), {'starts_on': f'2026-10-{day:02}'}
            if by == 'a rank':
                [mine] = [row for row in data['memberships'] if row['person_id'] == pid]
                data['categories'][uid('next')] = {**data['categories'][mine['category_id']], 'id': uid('next'), 'name': 'Next synthetic rank'}
                data['memberships'] += [{**mine, 'id': uid('promoted'), 'category_id': uid('next'), **since}]
                mine['ends_on'], who, since = since['starts_on'], one('category_ids', uid('next')), {}
            lines = [line('max', number, settings={limit['kind']: settings}), line('max', later, who=who, settings={limit['kind']: settings}, **since)]
            data['policies'].append(rule('days_in_a_row' if 'days in a row' in name else 'workload_limit', lines, data['workspace']['department_id']))

            def over(validation, *, data=data):
                return {(f['start'], f['end'], f['detail'].get('amount', f['detail'].get('maximum'))): f['detail'].get('actual', f['detail'].get('days'))
                        for f in finding_observations(validation) if f['severity'] == 'error' and f.get('person_id') == pid and f['rule_id'] == data['policies'][-1]['id']}
            before = over(evaluate(data))
            result, new, gone = planned(data)
            case = day, later, before, result['status'], new
            assert set(new) == {f'{joining[0]:02}', f'{apart[0]:02}'} and not gone, case
            after = over(result['validation'])
            assert all(before.get(period, 0) >= count for period, count in after.items()), (*case, after)
            seen += bool(before)
    assert seen >= 6


@pytest.mark.parametrize('kept, weekends, person', [([9], 1, 'same'), ([9, 16], 2, 'same')])
def test_at_the_limit_a_second_duty_on_a_worked_weekend_still_fits(cause_data, kept, weekends, person):
    data, pid = cause_data
    rota(data, pid, kept, (kept[-1] + 1, 13))
    policy(data, {**LIMITS['weekends in a period'][0], 'amount': weekends})
    data['availability'] += [{'id': uid('leave ' + p), 'person_id': p, 'kind': 'approved_leave', 'start': '2026-10-01T00:00:00+02:00',
                              'end': '2026-11-01T00:00:00+02:00'} for p in data['people'] if p != pid]
    result, new, _ = planned(data)
    assert result['status'] == 'candidate_feasible' and new == {f'{kept[-1] + 1:02}': pid}


def test_a_longer_run_gets_no_ordinary_work_on_an_overtime_day(cause_data):
    """Six days, the last two overtime: one over at most 3 and 2 more. An ordinary duty on day five would make it two over."""
    data, pid = cause_data
    rota(data, pid, [5, 6, 7, 8, 9, 10], (9, 13), (13, 8))
    for shift in data['shifts'][3:6]:
        shift['participants'][0]['overtime'] = True
    policy(data, LIMITS['days in a row, longer with overtime'][0])
    before = breaches(evaluate(data))
    result, new, _ = planned(data)
    assert result['status'] == 'candidate_with_gaps' and set(new) == {'09', '13'} and new['09'] != pid
    assert before and breaches(result['validation']) == before


def test_a_satisfied_weekend_minimum_never_opens_an_already_breached_weekend_cap(cause_data):
    """An already-satisfied minimum of 1 weekend must not let CP-SAT assign open Sat Oct 17 into an already-breached max 1 weekend."""
    data, pid = cause_data
    limit, kept, joining, apart = LIMITS['weekends in a period']
    rota(data, pid, kept, joining, apart)
    policy(data, limit)
    policy(data, {**BLOCK, 'comparison': 'minimum', 'metric': 'weekends', 'amount': 1, **WEEKEND}, {'person_id': pid})
    data['availability'] += [{'id': uid('leave ' + p), 'person_id': p, 'kind': 'approved_leave', 'start': '2026-10-01T00:00:00+02:00',
                              'end': '2026-11-01T00:00:00+02:00'} for p in data['people'] if p != pid]
    before = breaches(evaluate(data))
    result, new, _ = planned(data, diagnostic_proposal=True)
    assert result['status'] == 'candidate_with_gaps'
    assert {day: who == pid for day, who in new.items()} == {'13': True}
    assert '17' not in new and before and breaches(result['validation']) == before
