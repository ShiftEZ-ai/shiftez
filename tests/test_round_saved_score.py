"""Saved rota scores and warnings are checked against independently read drafts."""
from copy import deepcopy

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.worker.main import process_one, recover_checkpoint_candidate
from packages.domain import cp_sat, score, solver_resume
from packages.domain.solver_control import SolverControl
from packages.domain.validation import evaluate
from .test_allocation_quality import (assert_round_preferences, order_line, rank_counts, single_trainee_round,
                                      supervised_round)
from .test_generation_population import create, scope
from .test_participation_segments import at
from .test_rule_catalogue_api import person
from .test_solver_search_budget import store_checkpoints
from .test_staff_wishes import department_settings


def preferences(mode):
    return {'mode': mode, 'allocation_order': 'weighted',
            'scoring': {'weights': {k: int(k == 'preferences') for k in score.COMPONENTS}}}


def draft_score(data):
    return score.progress_score(score.schedule_score(data, evaluate(data), data['department']['generation_defaults']))


def check_live(launch, before, saved, objective):
    reasons, states = [], []

    class ObservedControl(SolverControl):
        def target_stop_reason(self, objective, best_bound):
            reason = super().target_stop_reason(objective, best_bound)
            reasons.append(reason)
            return reason

    for resumed in (False, True):
        updates = []
        reasons.clear()
        options = {**launch['generation_options'], 'target_score': 90}
        result = cp_sat.generate({**launch, 'generation_options': options}, 10, deterministic=True, workers=1,
            _control=ObservedControl(updates.append), checkpoint=None if resumed else store_checkpoints(states),
            resume_state=solver_resume.compress_state(states[0]) if resumed else None)
        assert_round_preferences(result, objective)
        if resumed:
            assert result['preparation_reused']
        summary = result['summary']
        assert score.progress_score(summary['score_before']) == before
        assert score.progress_score(summary['score_saved']) == saved
        live = [u['best_score'] for u in updates if u.get('stage') == 'improving' and u.get('best_score')]
        assert live and all(value == saved for value in live)
        assert reasons and ('target_score' in reasons) == (saved['total'] >= 90)
        # A proof in the same callback takes precedence over the requested early stop.
        if result['optimality_proven']:
            assert result['stop_reason'] == 'optimal'
        else:
            assert result['stop_reason'] == 'target_score' and result['search_stop']['reason'] == 'score'
            assert saved['total'] >= 90
    return result


@pytest.mark.parametrize('default,run,restricted', [
    ('rebalance', 'fill_gaps', False), ('fill_gaps', 'rebalance', False),
    ('rebalance', 'fill_gaps', True), ('fill_gaps', 'rebalance', True)])
def test_run_override_scores_actual_draft(cp_sat_engine, monkeypatch, default, run, restricted):
    h = cp_sat_engine
    h.command('admin', 'department.settings', {**department_settings(h), 'generation_defaults': preferences(default)},
              h.seed['department_id'], h.get('admin', '/api/me')['organisation']['revision'])
    typ, seat, (first, second) = single_trainee_round(h, monkeypatch, limited=False)
    h.policy({'kind': 'minimum_cover', 'minimum': 2}, {'service_ids': h.seed['services'][:1]})
    a = h.shift(h.workspace(), typ=typ, people=[first])
    w = h.shift(a['workspace'], typ=typ, people=[second], location=1, service=1)['workspace']
    before = draft_score(h.snapshot(w))
    audience = scope('person_ids', seat['person_id']) if restricted else None
    job = create(h, w, audience, generation_options={'mode': run, 'target_score': 90})
    assert process_one(h.app.state.engine, settings=h.settings, solver_workers=1)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job['id'])
        result, launch = row.result, row.input_snapshot
    assert result['status'] == 'candidate_feasible', result
    [change] = result['additions']
    assert not result['removals'] and change['shift_id'] == a['shift_id']
    assert change['participant']['person_id'] == seat['person_id']
    reply = h.command('coordinator', 'generation.apply', {'workspace_id': w['id'], 'job_id': job['id'],
        'reason': 'Apply the supervised place'}, revision=w['revision'])
    assert reply['reconciliation']['status'] == 'applied'
    saved = draft_score(h.snapshot(w))
    assert saved['total'] == (100 if default == 'fill_gaps' else 50)
    assert score.progress_score(reply['reconciliation']['validation']['score']) == saved
    actual = check_live(launch, before, saved, .5)
    assert score.progress_score(result['summary']['score_saved']) == saved
    assert score.progress_score(result['summary']['score_before']) == before
    prior = {**launch, 'shifts': h.snapshot(w)['shifts']}
    # This before score distinguishes the two modes even when the initial draft was empty of trainees.
    unchanged = cp_sat.generate(prior, 10, deterministic=True, workers=1)
    assert_round_preferences(unchanged, 1 if run == 'fill_gaps' or restricted else .5)
    assert score.progress_score(unchanged['summary']['score_before']) == saved
    assert score.progress_score(unchanged['summary']['score_saved']) == saved
    assert [a['participant']['person_id'] for a in actual['additions']] == [seat['person_id']]


@pytest.mark.parametrize('case', ['held', 'full', 'subset'])
def test_saved_warnings_use_saved_bookings(cp_sat_engine, monkeypatch, case):
    from .clock_support import freeze_clock
    from datetime import datetime

    h = cp_sat_engine
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    h.command('admin', 'department.settings', {**department_settings(h), 'generation_defaults': preferences('fill_gaps')},
              h.seed['department_id'], h.get('admin', '/api/me')['organisation']['revision'])
    trainee, first, second = h.seed['people']
    rule = order_line(int(case != 'held'), who=person(trainee),
                      settings={'allocation_preference': {'trainee_place': 1, 'count': 'places'}})
    typ, _ = supervised_round(h, 0, lines=[rule], single_trainee=True)
    h.policy({'kind': 'minimum_cover', 'minimum': 2}, {'service_ids': h.seed['services'][:1]})
    def supervisor(pid):
        return {'person_id': pid, 'start': at('08:00'), 'end': at('12:00'),
                'participation': 'supervisor', 'fixed': True}
    a = h.shift(h.workspace(), typ=typ, people=[supervisor(first)])
    w = h.shift(a['workspace'], typ=typ, people=[supervisor(second)], location=1, service=1)['workspace']
    if case == 'subset':
        w = h.shift(w, at('14:00'), at('16:00'), people=[], service=1)['workspace']
    before = h.snapshot(w)
    job = create(h, w, generation_options={'mode': 'fill_gaps'})
    assert process_one(h.app.state.engine, settings=h.settings, solver_workers=1)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job['id'])
        result, launch = row.result, row.input_snapshot
    assert result['status'] == 'candidate_feasible' and not result['removals']
    assert len(result['additions']) == (2 if case == 'subset' else 1)
    payload = {'workspace_id': w['id'], 'job_id': job['id'], 'reason': 'Check warnings after saving'}
    indexes = [i for i, change in enumerate(result['additions']) if change['shift_id'] == a['shift_id']]
    assert len(indexes) == 1
    if case == 'subset':
        payload['addition_indexes'] = indexes
    recovered = recover_checkpoint_candidate(launch, {'checkpointed': True,
        'additions': [result['additions'][indexes[0]]]})
    reply = h.command('coordinator', 'generation.apply', payload, revision=w['revision'])
    receipt = reply['reconciliation']
    assert receipt['allocation_quality'] == result['allocation_quality'] == recovered['allocation_quality']
    assert rank_counts(receipt['allocation_quality']) == {10: (2, 1)}
    if case == 'held':
        assert receipt['status'] == 'allocation_quality_held' and reply['proposal_retained']
        assert receipt['addition_indexes'] == receipt['removal_indexes'] == []
        assert h.snapshot(w) == before
        return
    assert receipt['status'] == 'applied' and receipt['addition_indexes'] == indexes
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.Workspace, w['id']).validation
    current = h.snapshot(w)
    fresh = evaluate(current)
    assert not any(f['code'] == 'OPEN_TRAINEE_PLACE' for f in fresh['findings'])
    assert stored['findings'] == fresh['findings']
    assert stored['allocation_rounds'] == fresh['allocation_rounds']
    assert '_apply_rounds' not in stored
    assert stored['warning_count'] == fresh['warning_count'] == receipt['validation']['warning_count']
    assert score.progress_score(stored['score']) == draft_score(current)


def test_movable_short_booking_is_a_full_duty_choice(h, monkeypatch):
    typ, seat, (first, second) = single_trainee_round(h, monkeypatch)
    h.policy({'kind': 'minimum_cover', 'minimum': 2}, {'assignment_type_id': typ})
    from .test_round_apply_bookings import historical_short_pair

    second['segments'] = [{'start': at('08:00'), 'end': at('10:00')}, {'start': at('11:00'), 'end': at('12:00')}]
    seat['end'] = at('10:00')
    w = historical_short_pair(h, typ, seat, [first, second])['workspace']
    launch = h.snapshot(w)
    launch.update(generation_options=preferences('rebalance'), generation_defaults=preferences('rebalance'))
    before = score.progress_score(score.schedule_score(launch, evaluate(launch)))
    after = deepcopy(launch)
    [duty] = after['shifts']
    next(p for p in duty['participants'] if p['person_id'] == seat['person_id'])['end'] = duty['end']
    saved = score.progress_score(score.schedule_score(after, evaluate(after)))
    assert saved['total'] == 100
    result = check_live(launch, before, saved, 1)
    [change] = result['additions']
    assert change['participant']['end'] == duty['end']
    assert change['participant']['supervisor_person_id'] == first['person_id']
    recovered = recover_checkpoint_candidate(launch, {**result, 'checkpointed': True})
    assert rank_counts(recovered['allocation_quality']) == {10: (1, 1)}
