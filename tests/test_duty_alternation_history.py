"""Duty alternation turns older than the snapshot's own weeks come from the fairness ledger, each counted once."""
import json

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import fairness as fairness_service
from apps.worker.main import process_one
from packages.domain.cp_sat import generate as solve_cpsat
from packages.domain.generation import generate as solve_greedy
from packages.domain.patterns import alternation_history_key, duty_alternation_policies, rotation_decision_rationale
from packages.domain.validation import evaluate, finding_observations
from tests.test_autoschedule_budget_api import budget_h  # noqa: F401
from tests.test_autoschedule_unknown_continue import counts, frozen_checkpoint, row_state


def booked(h, w, day, person, hour=8):
    start, end = f'{day}T{hour:02}:00:00+02:00', f'{day}T{hour + 4:02}:00:00+02:00'
    return h.shift(w, start=start, end=end, people=[person] if person else [])['workspace']


def published(h, start, end, rows):
    w = h.workspace(start=start, end=end)
    for row in rows:
        w = booked(h, w, *row)
    h.publish(w)


def alternation(h, people, **rule):
    return h.policy({'kind': 'duty_alternation', 'alternation_unit': 'day', **rule}, {'person_ids': list(people)}, severity='advisory')


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)], ids=['sqlite', 'postgresql'])
def world(request):
    """Two people. A has three turns two months back (one day holds two sessions) and one on each side of the day the
    snapshot's own weeks begin (5 November); B has one old turn."""
    h = request.getfixturevalue(request.param)
    a, b, _ = h.seed['people']
    published(h, '2026-10-04', '2026-10-11', [('2026-10-04', a), ('2026-10-05', a), ('2026-10-05', a, 13), ('2026-10-06', a),
                                              ('2026-10-07', b)])
    published(h, '2026-11-02', '2026-11-08', [('2026-11-04', a), ('2026-11-05', a)])
    return h, a, b


def next_rota(h, person=None):
    return booked(h, h.workspace(start='2026-12-06', end='2026-12-13'), '2026-12-07', person)


def first_turns(data):
    """Per rule: each person's prior turns before the new rota's first session, as the rationale shows them."""
    return {row['rule_id']: {p['person_id']: p['prior_turns'] for p in [*row['selected'], *row['skipped']]}
            for row in rotation_decision_rationale(data)}


SEQUENCES = [
    ({'sequence_starts_on': '2026-10-05'}, (4, 1)),   # 5 and 6 October, 4 and 5 November
    ({'sequence_starts_on': '2026-10-05', 'alternation_unit': 'session'}, (5, 1)),
    ({'sequence_starts_on': '2026-11-04'}, (2, 0)),   # one turn either side of the snapshot's first day
    ({'sequence_starts_on': '2026-11-05'}, (1, 0)),   # wholly inside the snapshot: nothing is read from the ledger
    ({}, (5, 1)),                                     # no date: the default Fair share period
]


def test_turns_reach_back_to_each_sequence_start(world):
    h, a, b = world
    rules = {alternation(h, (a, b), **rule)['id']: (rule, expected) for rule, expected in SEQUENCES}
    data = h.snapshot(next_rota(h))
    assert first_turns(data) == {rule_id: {a: expected[0], b: expected[1]} for rule_id, (_, expected) in rules.items()}
    recorded = {p['id']: alternation_history_key(p) in data['fairness_history'] for p in duty_alternation_policies(data)}
    assert recorded == {rule_id: rule.get('sequence_starts_on') != '2026-11-05' for rule_id, (rule, _) in rules.items()}
    assert json.loads(json.dumps(data['fairness_history'])) == data['fairness_history']


def test_checker_and_both_engines_use_the_recorded_turns_within_tolerance(world):
    h, a, b = world
    strict = alternation(h, (a, b), sequence_starts_on='2026-10-05')
    alternation(h, (a, b), sequence_starts_on='2026-10-05', tolerance_units=3)  # exactly the recorded difference
    h.policy({'kind': 'restriction'}, {'person_id': h.seed['people'][2]})  # only the two who alternate can take it
    draft = next_rota(h, a)
    [finding] = [f for f in finding_observations(evaluate(h.snapshot(draft))) if f['code'] == 'DUTY_ALTERNATION_ORDER']
    assert (finding['rule_id'], finding['person_id']) == (strict['id'], a)
    assert (finding['detail']['turns'], finding['detail']['fewest_turns']) == (4, 1)
    data = h.snapshot(next_rota(h))
    for engine in (solve_cpsat, solve_greedy):
        result = engine(data, 5, deterministic=True)
        assert [row['participant']['person_id'] for row in result['additions']] == [b], engine.__module__


def test_another_clinics_duties_are_not_this_lines_turns(world):
    h, a, b = world
    h.policy({'kind': 'duty_alternation', 'alternation_unit': 'day', 'sequence_starts_on': '2026-10-04'},
             {'person_ids': [a, b], 'service_id': h.seed['services'][1]}, severity='advisory')
    data = h.snapshot(next_rota(h))
    [policy] = duty_alternation_policies(data)
    assert data['fairness_history'][alternation_history_key(policy)]['people'] == {}


def test_history_is_read_once_with_the_balance_goals(world, monkeypatch):
    h, a, b = world
    alternation(h, (a, b), sequence_starts_on='2026-10-05')
    w = next_rota(h)
    calls = []
    read = fairness_service.current_publications

    def counted(*args, **kwargs):
        calls.append(args)
        return read(*args, **kwargs)

    data = h.snapshot(w)
    monkeypatch.setattr(fairness_service, 'current_publications', counted)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, w['id']) is not None
        fairness_service.history(db, data, [])
    assert len(calls) == 1


def test_ranked_fair_turns_and_alternation_read_the_same_record_without_changing_each_other(world, monkeypatch):
    from packages.contracts import schemas
    from packages.domain.ranked_turns import ranked_goals

    h, a, b = world
    monkeypatch.setattr(schemas, 'CANDIDATE_TIER_WRITES', True)
    tier = {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [a, b]}]}
    order = h.policy({'kind': 'balance_goal', 'metric': 'duties', 'service_ids': [h.seed['services'][0]],
                      'aim': schemas.RANKED_TURNS, 'turn_period': 'rota', 'history_length': 2, 'history_unit': 'months',
                      'tiers': [tier]})

    def recorded():
        data = h.snapshot(next_rota(h))  # a rota keeps the rules it was created with
        assert [p['id'] for p in ranked_goals(data)] == [order['id']]
        turns = {alternation_history_key(p) for p in duty_alternation_policies(data)}
        history = data['fairness_history']
        return {key: row for key, row in history.items() if key not in turns}, {key: history[key] for key in turns}

    alone, none = recorded()
    rule = alternation(h, (a, b), sequence_starts_on='2026-10-05')
    ranked, turns = recorded()
    assert none == {} and ranked == alone
    # The order counts the duties of its own two months (from 6 October), the alternation its turns before 5 November.
    assert [{pid: row['value'] for pid, row in entry['people'].items() if row['value']} for entry in ranked.values()] == [{a: 3, b: 1}]
    assert [{pid: row['value'] for pid, row in entry['people'].items()} for entry in turns.values()] == [{a: 3, b: 1}]
    assert first_turns(h.snapshot(next_rota(h)))[rule['id']] == {a: 4, b: 1}


@pytest.mark.parametrize('world', ['h'], indirect=True)
def test_checkpoint_from_before_recorded_turns_is_refused_and_a_fresh_run_counts_them(budget_h, world):  # noqa: F811
    """cp-sat-69 did not count turns older than the snapshot, so its saved model must not continue under the new counts."""
    h, a, b = world
    alternation(h, (a, b), sequence_starts_on='2026-10-05')
    h.policy({'kind': 'restriction'}, {'person_id': h.seed['people'][2]})  # only the two who alternate can take it
    engine = h.app.state.engine
    workspace, job, frozen = frozen_checkpoint(h, 'compiler', 'cp-sat-69', next_rota(h))
    with transaction(engine) as db:
        before = counts(db)
    refused = h.command('coordinator', 'job.continue', {'minutes': 10, 'reason': 'Continue the earlier model'},
                        job['id'], status=409)
    assert refused['error']['code'] == 'STALE_SCHEDULER'
    with transaction(engine) as db:
        assert row_state(db.get(m.Job, job['id'])) == frozen and counts(db) == before
    fresh = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                      revision=workspace['revision'])['job']
    assert process_one(engine, settings=h.settings)
    with transaction(engine) as db:
        assert [row['participant']['person_id'] for row in db.get(m.Job, fresh['id']).result['additions']] == [b]
