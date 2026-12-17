"""Worked weekends in workload blocks: the configured weekend shape decides what counts, and a weekend that crosses
a block boundary counts in each block it touches. Synthetic data only.

Calendar (Etc/GMT-2): 2026-10-04 is a Sunday, so 10 and 17 October are Saturdays."""
from ortools.sat.python import cp_model
import pytest

from packages.domain.cp_sat_quotas import add_quotas
from packages.domain.validation import evaluate

SATURDAY_SUNDAY = {'weekend_start': 5, 'weekend_days': 2}


def weekends_rule(comparison, amount, first, last, days, anchor, shape):
    return {'kind': 'block_quota', 'metric': 'weekends', 'comparison': comparison, 'amount': amount,
            'starts_on': first, 'ends_on': last, 'window_alignment': 'fixed', 'window_days': days,
            'window_anchor_on': anchor, **shape}


def duties(h, workspace, person, times):
    for start, end in times:
        workspace = h.shift(workspace, people=[person], start=start, end=end)['workspace']
    return h.snapshot(workspace)


def day(date, start='08', end='12'):
    return (f'{date}T{start}:00:00+02:00', f'{date}T{end}:00:00+02:00')


def rows(snapshot, policy, person):
    return sorted((r['starts_on'], r['ends_on'], r['actual'], r['status'])
                  for r in evaluate(snapshot)['quota_report']['rows']
                  if r['policy_id'] == policy['id'] and r['person_id'] == person)


def by_start(snapshot, person):
    return {s['start'][:10]: s for s in snapshot['shifts'] if any(p['person_id'] == person for p in s['participants'])}


def participant(shift, person):
    return next(p for p in shift['participants'] if p['person_id'] == person)


# Saturday 10, Sunday 11 and Friday 16 October: each shape sees different weekends in the same three duties.
@pytest.mark.parametrize('shape,expected', [
    (SATURDAY_SUNDAY, 1),                             # Sat 10 and Sun 11 are one weekend; Friday is a weekday
    ({}, 2),                                          # the contract default, Friday and Saturday: Sat 10 and Fri 16
    ({'weekend_start': 6, 'weekend_days': 2}, 1),     # Sunday and Monday: only Sun 11
    ({'weekend_start': 4, 'weekend_days': 3}, 2),     # Friday to Sunday: 9-11 and 16-18
])
def test_validator_counts_worked_weekends_by_the_configured_shape(h, shape, expected):
    person = h.seed['people'][0]
    policy = h.policy(weekends_rule('maximum', 1, '2026-10-04', '2026-10-18', 14, '2026-10-04', shape),
                      {'person_id': person})
    snapshot = duties(h, h.workspace(start='2026-10-04', end='2026-10-18'), person,
                      [day('2026-10-10'), day('2026-10-11'), day('2026-10-16')])
    [(first, last, actual, status)] = rows(snapshot, policy, person)
    assert (first, last, actual) == ('2026-10-04', '2026-10-18', expected)
    assert status == ('met' if expected == 1 else 'above_maximum')
    codes = {f['code'] for f in evaluate(snapshot)['findings']
             if f.get('rule_id') == policy['id'] and f.get('person_id') == person}
    assert ('QUOTA_ABOVE_MAXIMUM' in codes) is (expected > 1)


@pytest.mark.parametrize('shape,placed', [
    (SATURDAY_SUNDAY, {'2026-10-16'}),  # Sunday 18 would be a second weekend; Friday 16 is a weekday
    ({}, {'2026-10-18'}),               # the default makes Friday 16 the second weekend and Sunday a weekday
])
def test_solver_caps_worked_weekends_by_the_configured_shape(h, shape, placed):
    person = h.seed['people'][0]
    h.policy(weekends_rule('maximum', 1, '2026-10-04', '2026-10-25', 21, '2026-10-04', shape), {'person_id': person})
    snapshot = duties(h, h.workspace(start='2026-10-04', end='2026-10-25'), person,
                      [day('2026-10-10'), day('2026-10-16'), day('2026-10-18')])
    shifts = by_start(snapshot, person)
    model = cp_model.CpModel()
    open_ = {d: model.new_bool_var(f'duty_{d}') for d in ('2026-10-16', '2026-10-18')}
    by_person = {person: [(shifts[d], participant(shifts[d], person), None, None, open_.get(d, 1)) for d in sorted(shifts)]}
    assert add_quotas(model, snapshot, by_person, lambda *_: None) == []
    model.maximize(sum(open_.values()))
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_time_in_seconds = 5
    assert solver.solve(model) == cp_model.OPTIMAL
    assert {d for d, x in open_.items() if solver.value(x)} == placed


# Seven-day blocks anchored on Sunday 4 October: Saturday 10 ends the first block and Sunday 11 starts the second,
# so the Saturday-Sunday weekend of 10-11 October crosses the boundary.
@pytest.mark.parametrize('times,actual', [
    ([day('2026-10-10'), day('2026-10-11')], (1, 1)),
    ([day('2026-10-10', '20', '23'), ('2026-10-10T23:00:00+02:00', '2026-10-11T08:00:00+02:00')], (1, 1)),
    ([day('2026-10-10')], (1, 0)),
    ([day('2026-10-11')], (0, 1)),
])
def test_a_weekend_crossing_two_blocks_counts_in_each_block_it_touches(h, times, actual):
    person = h.seed['people'][0]
    policy = h.policy(weekends_rule('maximum', 1, '2026-10-04', '2026-10-18', 7, '2026-10-04', SATURDAY_SUNDAY),
                      {'person_id': person})
    snapshot = duties(h, h.workspace(start='2026-10-04', end='2026-10-18'), person, times)
    assert rows(snapshot, policy, person) == [
        ('2026-10-04', '2026-10-11', actual[0], 'met'), ('2026-10-11', '2026-10-18', actual[1], 'met')]


def test_a_crossing_weekend_is_strict_for_a_maximum_in_both_blocks(h):
    person = h.seed['people'][0]
    policy = h.policy(weekends_rule('maximum', 0, '2026-10-04', '2026-10-18', 7, '2026-10-04', SATURDAY_SUNDAY),
                      {'person_id': person})
    snapshot = duties(h, h.workspace(start='2026-10-04', end='2026-10-18'), person,
                      [('2026-10-10T20:00:00+02:00', '2026-10-11T08:00:00+02:00')])
    assert rows(snapshot, policy, person) == [
        ('2026-10-04', '2026-10-11', 1, 'above_maximum'), ('2026-10-11', '2026-10-18', 1, 'above_maximum')]


def test_a_crossing_weekend_credits_a_minimum_in_both_blocks_for_validator_and_solver(h):
    person = h.seed['people'][0]
    policy = h.policy(weekends_rule('minimum', 1, '2026-10-04', '2026-10-18', 7, '2026-10-04', SATURDAY_SUNDAY),
                      {'person_id': person})
    snapshot = duties(h, h.workspace(start='2026-10-04', end='2026-10-18'), person,
                      [('2026-10-10T20:00:00+02:00', '2026-10-11T08:00:00+02:00')])
    assert rows(snapshot, policy, person) == [
        ('2026-10-04', '2026-10-11', 1, 'met'), ('2026-10-11', '2026-10-18', 1, 'met')]
    [shift] = by_start(snapshot, person).values()
    model = cp_model.CpModel()
    worked = model.new_bool_var('overnight')
    by_person = {person: [(shift, participant(shift, person), None, None, worked)]}
    assert add_quotas(model, snapshot, by_person, lambda *_: None) == []
    model.minimize(worked)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_time_in_seconds = 5
    assert solver.solve(model) == cp_model.OPTIMAL
    assert solver.value(worked) == 1  # one overnight duty is the only way to meet both blocks' minimum
