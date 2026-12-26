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
