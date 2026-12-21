"""Supervised minimum prechecks count each weekend once and read every authority interval of a duty.

Each flagged case is proved infeasible by the solver without the precheck, and each control is solved and checked,
so the precheck stays a sound lower-bound finding: it may miss a shortfall but never reports a false one.
"""
import copy

import pytest

from packages.domain.finding_causes import quota_shortfalls
from packages.domain.validation import prepare_assignment_trials
from tests.golden_checks import feasible, solve

NIGHT = '2026-10-05T20:00:00+02:00', '2026-10-06T08:00:00+02:00'


def supervised(h, trainees, cap, rule, end):
    for person in trainees:
        h.command('admin', 'membership.create', {'person_id': person, 'category_id': h.seed['trainee_category'],
                                                 'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Synthetic supervised session', 'starts_on': '2020-01-01',
        'definition': {'requirements': [], 'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
                       'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': cap,
                       'require_pairing': False}}})['record']['id']
    h.policy({'kind': 'block_quota', 'comparison': 'minimum', 'starts_on': '2026-10-04', 'ends_on': end,
              'assignment_type_ids': [typ], **rule}, {'person_ids': trainees})
    return typ


def snapshot(h, typ, times, end, people):
    w = h.workspace(end=end)
    for start, finish in times:
        w = h.shift(w, typ=typ, start=start, end=finish, people=[])['workspace']
    data = h.snapshot(w)
    data['people'] = {pid: data['people'][pid] for pid in people}
    return data


def proved(data, expected):
    rows = quota_shortfalls(prepare_assignment_trials(copy.deepcopy(data)))
    assert [(row['code'], row['person_ids'], row['required'], row['possible']) for row in rows] == expected, rows
    if expected:
        result = solve(data, 1, feasibility_only=True)
        assert result['status'] == 'requirements_conflict', result
    else:
        feasible(data, solve(data, 1, feasibility_only=True))


@pytest.mark.parametrize('second_weekend_sessions', [1, 2])
def test_supervised_weekend_minimum_counts_each_weekend_once(h, second_weekend_sessions):
    supervisor, *trainees = h.seed['people'][:3]
    typ = supervised(h, trainees, 1, {'metric': 'weekends', 'amount': 2, 'weekend_start': 4, 'weekend_days': 2},
                     '2026-10-18')
    first = [('2026-10-09', '08', '12'), ('2026-10-09', '14', '18'), ('2026-10-10', '08', '12')]
    second = [('2026-10-16', '08', '12'), ('2026-10-17', '08', '12')][:second_weekend_sessions]
    times = [(f'{day}T{a}:00:00+02:00', f'{day}T{b}:00:00+02:00') for day, a, b in first + second]
    # Per session, four supervised places look enough for four weekends; the first weekend serves two trainees once.
    expected = [] if second_weekend_sessions == 2 else [('SUPERVISED_MINIMUM_SHORTFALL', sorted(trainees), 4, 3)]
    proved(snapshot(h, typ, times, '2026-10-18', [supervisor, *trainees]), expected)


@pytest.mark.parametrize('lapsed', [False, True])
def test_supervised_minimum_reads_every_authority_interval(h, lapsed):
    supervisor, trainee = h.seed['people'][:2]
    typ = supervised(h, [trainee], 1, {'metric': 'duties', 'amount': 1}, '2026-10-11')
    data = snapshot(h, typ, [NIGHT], '2026-10-11', [supervisor, trainee])
    if lapsed:
        # The only supervisor's authority ends at local midnight, inside the night duty.
        [grant] = [row for row in data['grants'] if row['person_id'] == supervisor
                   and row['capability_id'] == h.seed['supervisor_capability']]
        grant['ends_on'] = '2026-10-06'
    proved(data, [('SUPERVISED_MINIMUM_SHORTFALL', [trainee], 1, 0)] if lapsed else [])


@pytest.mark.parametrize('cap', [1, 2])
def test_supervised_minimum_checks_split_original_work(h, cap):
    supervisor, *trainees = h.seed['people'][:3]
    typ = supervised(h, trainees, cap, {'metric': 'duties', 'amount': 1}, '2026-10-11')
    data = snapshot(h, typ, [NIGHT], '2026-10-11', [supervisor, *trainees])
    [night] = data['shifts']
    # Existing split work: present for the whole evening, off for most of the night.
    night['participants'].append({
        'id': 'synthetic-split', 'shift_id': night['id'], 'person_id': trainees[0], 'start': NIGHT[0],
        'end': NIGHT[1], 'participation': 'trainee', 'overtime': False, 'revision': 1,
        'segments': [{'start': NIGHT[0], 'end': '2026-10-06T00:00:00+02:00'},
                     {'start': '2026-10-06T07:30:00+02:00', 'end': NIGHT[1]}]})
    # The evening needs a supervised place for both trainees.
    proved(data, [('SUPERVISED_MINIMUM_SHORTFALL', sorted(trainees), 2, 1)] if cap == 1 else [])
