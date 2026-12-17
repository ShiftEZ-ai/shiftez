"""One worked-weekend definition: an overnight duty crossing a weekend edge counts the same everywhere.

Workload limits, consecutive weekends, fair share (planned, ledger and solver) and the person workload view all
credit every configured weekend the presence overlaps (packages/domain/weekends.py). Synthetic data only.
"""
from datetime import date, timedelta

import pytest
from ortools.sat.python import cp_model

from apps.api.services.person_workload import _weekends
from packages.domain import fairness as f
from packages.domain.cp_sat_goals import add_balance_goals
from packages.domain.time import aware
from packages.domain.validation import evaluate
from packages.domain.weekends import participant_weekends, weekend_of


# shape -> overnight duty (start, end), the weekend it works, and a day duty on the following weekend.
# The rota runs 2026-10-04 (a Sunday) to 2026-10-18.
CASES = {
    'default-into': ((4, 2), ('2026-10-08T20:00', '2026-10-09T08:00'), date(2026, 10, 9), '2026-10-16'),
    'default-out': ((4, 2), ('2026-10-10T20:00', '2026-10-11T08:00'), date(2026, 10, 9), '2026-10-16'),
    'custom-into': ((5, 2), ('2026-10-09T20:00', '2026-10-10T08:00'), date(2026, 10, 10), '2026-10-17'),
    'custom-out': ((5, 2), ('2026-10-11T20:00', '2026-10-12T08:00'), date(2026, 10, 10), '2026-10-17'),
}


def stamp(local):
    return local + ':00+02:00'


def solver_penalty(data, goal):
    model, choices, participants = cp_model.CpModel(), {}, {}
    focus = set(data['focus_ids'])
    for shift in data['shifts']:
        for participant in shift['participants']:
            key = shift['id'], participant['person_id']
            choices[key] = model.new_bool_var(str(key))
            participants[key] = participant
            model.add(choices[key] == 1)
    terms, _ = add_balance_goals(model, {**data, 'policies': [goal]}, choices, participants, {}, {}, focus, {'medium': 3})
    model.minimize(sum(terms))
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.max_time_in_seconds = 5
    assert solver.solve(model) == cp_model.OPTIMAL
    return solver.objective_value


@pytest.mark.parametrize('case', CASES, ids=list(CASES))
def test_overnight_weekend_edge_counts_once_everywhere(h, case):
    (start, length), (night_start, night_end), worked, next_day = CASES[case]
    shape = {'weekend_start': start, 'weekend_days': length}
    person = h.seed['people'][0]
    limit = h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-18', 'metric': 'weekends',
                      'comparison': 'maximum', 'amount': 1, **shape}, {'person_id': person})
    run = h.policy({'kind': 'max_consecutive_weekends', 'maximum': 1, 'overtime_only': False, **shape},
                   {'person_id': person})
    goals = {amount: h.policy({'kind': 'balance_goal', 'metric': 'weekends', 'aim': 'target', 'amount': amount,
                               'period': 'rota', **shape}, {'person_id': person}, severity='advisory')
             for amount in (1, 2)}
    w = h.workspace(start='2026-10-04', end='2026-10-18')
    w = h.shift(w, start=stamp(night_start), end=stamp(night_end), people=[person])['workspace']
    w = h.shift(w, start=stamp(next_day + 'T08:00'), end=stamp(next_day + 'T12:00'), people=[person])['workspace']
    data = h.snapshot(w)
    night = next(p for s in data['shifts'] for p in s['participants'] if aware(p['start']) == aware(stamp(night_start)))
    assert participant_weekends(night, data['organisation']['timezone'], shape) == {worked}
    expected = {worked, date.fromisoformat(next_day)}
    assert weekend_of(date.fromisoformat(next_day), shape) == date.fromisoformat(next_day) == worked + timedelta(days=7)

    # Workload limit and consecutive weekends: both weekends count.
    checked = evaluate(data)
    assert [r['actual'] for r in checked['quota_report']['rows']
            if r['policy_id'] == limit['id'] and r['person_id'] == person] == [2], checked['quota_report']
    assert any(x['code'] == 'CONSECUTIVE_WEEKENDS' and x.get('person_id') == person
               for x in checked['findings']), checked['findings']

    # Fair share: this rota's count, the ledger history reads, and the solver all see two weekends.
    target = {amount: next(p for p in f.balance_goals(data) if p['id'] == goals[amount]['id']) for amount in (1, 2)}
    values, _ = f.planned(data, target[2], who=[person])
    assert values[person] == 2
    ledger_days = {day for pid, _, key, day, _ in f.ledger_facts(data) if pid == person and key == 'days_worked'}
    assert {weekend_of(day, shape) for day in ledger_days} - {None} == expected
    assert solver_penalty(data, target[2]) == 0 < solver_penalty(data, target[1])

    # The person's workload view counts the same weekends.
    data['policies'] = [p for p in data['policies'] if p['id'] == run['id']]
    assert [row['value'] for row in _weekends(data, person, date(2026, 10, 4), date(2026, 10, 18))] == [2]
