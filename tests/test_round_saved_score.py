"""Saved rota scores and warnings are checked against independently read drafts."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.worker.main import process_one, recover_checkpoint_candidate, recover_saved_checkpoint
from packages.domain import cp_sat, score, solver_resume
from packages.domain.proposal_reconciliation import overlay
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


def confirmed_run(launch, states, **kwargs):
    """Use a solver-confirmed prefix and the worker's full admission path."""
    from packages.domain.solver_rules import COMPILER_VERSION

    launch = {**launch, 'generation_engine': 'cp_sat', 'compiler_version': COMPILER_VERSION}
    confirmed = []

    def capture(state):
        store_checkpoints(states)(state)
        if (state.get('result') or {}).get('checkpointed') and state.get('provisional') is False:
            confirmed.append(states[0])

    result = cp_sat.generate(launch, 10, deterministic=True, workers=1, checkpoint=capture, **kwargs)
    assert confirmed, result
    witness = confirmed[-1]
    job = SimpleNamespace(input_snapshot=launch, input_fingerprint=launch['fingerprint'], result=None,
                          search_control=None, read_metadata=None,
                          resume_state=solver_resume.compress_state(witness), resume_checkpoint=witness)
    assert witness['has_solution']
    prepared = solver_resume.restore(solver_resume.decompress_state(job.resume_state), witness['key'])
    assert cp_sat.valid_decision_prefix(prepared['model'], witness['hint'], prepared['score_variable_start'])
    assignments = cp_sat.checkpoint_assignments(prepared, witness['hint'])
    assert assignments == witness['checkpoint_assignments']
    assert cp_sat.checkpoint_candidate(launch, prepared, witness['hint'], assignments) == witness['result']
    recovered = recover_saved_checkpoint(job, {'status': 'needs_more_time', 'stop_reason': 'operator_stop'})
    return result, witness['result'], recovered


def check_live(launch, before, saved, objective, *, recovery=False):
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
        run = {**launch, 'generation_options': options}
        control = ObservedControl(updates.append)
        if recovery and not resumed:
            result, witness, recovered = confirmed_run(run, states, _control=control)
            assert recovered['validation']['valid'] and not recovered['optimality_proven']
            assert recovered['stop_reason'] == 'operator_stop' and not recovered['score_completed']
            for field in ('additions', 'removals'):
                assert recovered[field] == witness[field]
            draft = {**score.saved_draft(overlay(run, recovered, range(len(recovered['additions'])), range(len(recovered['removals'])))),
                     'generation_options': run['generation_defaults']}
            assert draft_score(draft) == saved
        else:
            result = cp_sat.generate(run, 10, deterministic=True, workers=1,
                _control=control, checkpoint=None if resumed else store_checkpoints(states),
                resume_state=solver_resume.compress_state(states[0]) if resumed else None)
        assert_round_preferences(result, objective)
        if resumed:
            assert result['preparation_reused']
        summary = result['summary']
        assert score.progress_score(summary['score_before']) == before
        assert score.progress_score(summary['score_saved']) == saved
        assert summary['score'] == summary['score_saved']
        live = [u['best_score'] for u in updates if u.get('stage') == 'improving' and u.get('best_score')]
        assert live and all(value == saved for value in live)
        assert reasons and ('target_score' in reasons) == (saved['total'] >= 90)
        # A proof in the same callback takes precedence over the requested early stop.
        if result['optimality_proven']:
            assert result['stop_reason'] == 'optimal'
            assert result['search_stop']['reason'] in ('optimal', 'model_proven')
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
    applied = h.snapshot(w)
    prior = {**launch, 'shifts': applied['shifts'],
             **({'applied_planning_population': applied['applied_planning_population']}
                if 'applied_planning_population' in applied else {})}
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


@pytest.mark.parametrize('case', ['removed', 'eligible_trigger', 'ineligible_trigger'])
def test_saved_opportunities_after_rebalance(cp_sat_engine, monkeypatch, case):
    from .test_allocation_quality import require_paired_cover
    from .test_round_participation import extra_supervisor

    h = cp_sat_engine
    removed = case == 'removed'
    default = 'rebalance' if removed else 'fill_gaps'
    h.command('admin', 'department.settings', {**department_settings(h), 'generation_defaults': preferences(default)},
              h.seed['department_id'], h.get('admin', '/api/me')['organisation']['revision'])
    typ, seat, (first, second) = single_trainee_round(h, monkeypatch, limited=False, minimum=0 if removed else 1)
    pid = seat['person_id']
    if removed:
        # Only the incumbent can move to the second duty. Reinstatement at launch
        # preserves the break, but after removal a new booking needs continuous cover.
        first['segments'] = seat['segments'] = [
            {'start': at('08:00'), 'end': at('10:00')}, {'start': at('11:00'), 'end': at('12:00')}]
        h.policy({'kind': 'minimum_cover', 'minimum': 2}, {'service_ids': h.seed['services'][1:2]})
        a = h.shift(h.workspace(), typ=typ, people=[first, seat])
        destination = h.shift(a['workspace'], typ=typ, people=[second], location=1, service=1)
        audience = None
    else:
        trigger = extra_supervisor(h)
        require_paired_cover(h, typ, {'person_id': trigger})
        h.policy({'kind': 'minimum_cover', 'minimum': 3}, {'assignment_type_id': typ})
        if case == 'ineligible_trigger':
            h.command('coordinator', 'availability.record', {'person_id': trigger, 'kind': 'recorded_leave',
                'start': at('08:00'), 'end': at('12:00'), 'private_reason': 'Synthetic absence'})
        destination = h.shift(h.workspace(), typ=typ, people=[first, second])
        audience = scope('person_ids', pid)
    w = destination['workspace']
    before = draft_score(h.snapshot(w))
    job = create(h, w, audience, generation_options={'mode': 'rebalance', 'target_score': 90})
    assert process_one(h.app.state.engine, settings=h.settings, solver_workers=1)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job['id'])
        result, launch = row.result, row.input_snapshot
    assert_round_preferences(result, .5)
    [change] = result['additions']
    assert change['shift_id'] == destination['shift_id'] and change['participant']['person_id'] == pid
    assert [(r['shift_id'], r['person_id']) for r in result['removals']] == ([(a['shift_id'], pid)] if removed else [])
    reply = h.command('coordinator', 'generation.apply', {'workspace_id': w['id'], 'job_id': job['id'],
        'reason': 'Save the supervised booking'}, revision=w['revision'])
    assert reply['reconciliation']['status'] == 'applied'
    draft = h.snapshot(w)
    [booked] = [p for s in draft['shifts'] for p in s['participants'] if p['person_id'] == pid]
    assert not booked.get('segments') and booked['supervisor_person_id'] == change['participant']['supervisor_person_id']
    if removed:
        assert booked['supervisor_person_id'] == second['person_id']
    else:
        assert all(p['person_id'] != trigger for s in draft['shifts'] for p in s['participants'])
    saved = draft_score(draft)
    assert saved['total'] == (50 if case == 'ineligible_trigger' else 100)
    assert score.progress_score(reply['reconciliation']['validation']['score']) == saved
    assert score.progress_score(result['summary']['score_before']) == before
    assert score.progress_score(result['summary']['score_saved']) == saved
    check_live(launch, before, saved, .5, recovery=True)


@pytest.mark.parametrize('case', ['relink', 'ineligible_trigger', 'fixed'])
def test_saved_mentor_uses_final_link_in_restricted_run(cp_sat_engine, monkeypatch, case):
    from .test_allocation_quality import require_paired_cover
    from .test_round_participation import extra_supervisor

    h = cp_sat_engine
    defaults = preferences('fill_gaps')
    h.command('admin', 'department.settings', {**department_settings(h), 'generation_defaults': defaults},
              h.seed['department_id'], h.get('admin', '/api/me')['organisation']['revision'])
    typ, seat, (first, second) = single_trainee_round(h, monkeypatch, limited=False)
    pid = seat['person_id']
    trigger = extra_supervisor(h)
    require_paired_cover(h, typ, {'person_id': trigger})
    if case == 'ineligible_trigger':
        h.command('coordinator', 'availability.record', {'person_id': trigger, 'kind': 'recorded_leave',
            'start': at('08:00'), 'end': at('12:00'), 'private_reason': 'Synthetic absence'})
    seat['fixed'] = case == 'fixed'
    mentor = (first if seat['fixed'] else second)['person_id']
    h.configure('mentorships', {'person_id': pid, 'mentor_id': mentor, 'starts_on': '2026-10-01',
        'ends_on': '2026-11-01', 'strength': 'required'}, role='coordinator')
    h.policy({'kind': 'minimum_cover', 'minimum': 3}, {'service_ids': h.seed['services'][:1]})
    a = h.shift(h.workspace(), typ=typ, people=[first, seat])
    w = h.shift(a['workspace'], at('14:00'), at('18:00'), typ=typ, service=1, location=1,
                people=[{**first, 'start': at('14:00'), 'end': at('18:00')}])['workspace']
    before = draft_score(h.snapshot(w))
    audience = scope('person_ids', pid, second['person_id'], protection='rebalance_selected')
    job = create(h, w, audience, session_ids=[a['shift_id']], generation_options={**defaults, 'target_score': 90})
    assert process_one(h.app.state.engine, settings=h.settings, solver_workers=1)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job['id'])
        result, launch = row.result, row.input_snapshot
    assert result['status'] == 'candidate_feasible', result
    assert [r['person_id'] for r in result['removals']] == ([] if seat['fixed'] else [pid])
    assert {r['participant']['person_id'] for r in result['additions']} == (
        {second['person_id']} if seat['fixed'] else {second['person_id'], pid})
    reply = h.command('coordinator', 'generation.apply', {'workspace_id': w['id'], 'job_id': job['id'],
        'reason': 'Save the required mentor'}, revision=w['revision'])
    assert reply['reconciliation']['status'] == 'applied'
    draft = h.snapshot(w)
    [booked] = [p for s in draft['shifts'] for p in s['participants'] if p['person_id'] == pid]
    assert booked['supervisor_person_id'] == mentor and booked['fixed'] == seat['fixed']
    saved = draft_score(draft)
    assert saved['total'] == 75
    assert score.progress_score(reply['reconciliation']['validation']['score']) == saved
    assert score.progress_score(result['summary']['score_saved']) == saved
    check_live(launch, before, saved, .75, recovery=True)


def lead_turn_duties(h, lead, alternative):
    from .test_manual_supervision_staffing import propose

    typ = h.configure('assignment_types', {'name': 'Lead turns', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2}]}})['record']['id']
    where = {'conditions': [{'field': 'assignment_type_ids', 'values': [typ]}]}
    who = {'conditions': [{'field': 'person_ids', 'values': [lead, alternative]}]}
    propose(h, 'team_leads', [{'where': where, 'who': who, 'numbers': {
        'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 1, 'level': 'mandatory'}}}])
    propose(h, 'fair_share', [{'where': where, 'who': None, 'numbers': {'apply': {'value': None, 'level': 'medium'}},
        'settings': {'balance_goal': {'metric': 'lead_turns', 'period': 'rota', 'aim': 'least_used_lead'}}}])
    return typ


@pytest.mark.parametrize('fixed', [False, True])
def test_minimum_repair_scores_only_saved_protection(h, monkeypatch, fixed):
    check_minimum_repair(h, monkeypatch, fixed)


@pytest.mark.parametrize('alternative_fixed', [False, True])
def test_minimum_repair_keeps_saved_lead_preference_and_warning(h, monkeypatch, alternative_fixed):
    check_minimum_repair(h, monkeypatch, fixed=True, alternative_fixed=alternative_fixed)


def check_minimum_repair(h, monkeypatch, fixed, alternative_fixed=None):
    from packages.domain import generation
    from .test_generation_apply_scale import completed_proposal
    from .test_round_participation import extra_supervisor

    h.command('admin', 'department.settings', {**department_settings(h), 'generation_defaults': preferences('rebalance')},
              h.seed['department_id'], h.get('admin', '/api/me')['organisation']['revision'])
    typ, seat, (first, second) = single_trainee_round(h, monkeypatch, limited=False)
    short = extra_supervisor(h)
    h.command('coordinator', 'availability.record', {'person_id': short, 'kind': 'recorded_leave',
        'start': at('08:00'), 'end': at('12:00'), 'private_reason': 'Synthetic absence'})
    duty = h.configure('assignment_types', {'name': 'Quota repair duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 6, 'maximum': 6}]}})['record']['id']
    h.policy({'kind': 'block_quota', 'comparison': 'minimum', 'amount': 1, 'metric': 'duties',
              'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}, {'person_id': short})
    if alternative_fixed is not None:
        led = lead_turn_duties(h, first['person_id'], second['person_id'])
        h.policy({'kind': 'restriction'}, {'person_id': short, 'assignment_type_id': led})
    people = [first, second] + ([{**seat, 'fixed': True}] if fixed else [])
    a = h.shift(h.workspace(), typ=typ, people=people)
    c = h.shift(a['workspace'], at('14:00'), at('18:00'), typ=duty, people=[first['person_id']])
    w = c['workspace']
    expected_warnings = []
    if alternative_fixed is not None:
        for day in ('2026-10-05', '2026-10-06'):
            hours = {'start': at('08:00', day), 'end': at('12:00', day)}
            roster = [{**hours, 'person_id': first['person_id'], 'team_lead': True, 'fixed': False}]
            if day == '2026-10-06':
                roster.append({**hours, 'person_id': second['person_id'], 'fixed': alternative_fixed})
            later = h.shift(w, typ=led, people=roster, **hours)
            w = later['workspace']
        if not alternative_fixed:
            expected_warnings.append((later['shift_id'], first['person_id'], 'warning'))
    data = h.snapshot(w)
    defaults = data['department']['generation_defaults']
    data.update(generation_defaults=defaults, generation_options={**defaults, 'diagnostic_seconds': 5})
    original = deepcopy(data)
    before = score.schedule_score(data, evaluate(data), defaults)
    existing = sum(len(s['participants']) for s in data['shifts'])
    additions = [] if fixed else [{'shift_id': a['shift_id'], 'participant': seat}]
    partial = {'status': 'candidate_with_gaps', 'input_fingerprint': data['fingerprint'],
               'additions': additions, 'removals': [], 'summary': {'score_before': before,
               'existing_assignments': existing, 'changes_kept': existing}}
    partial['validation'] = evaluate(overlay(data, partial, range(len(additions)), []))
    assert generation.deficit_score(partial['validation']) == (5, 1, 0)
    repaired = generation.repair_minima(data, partial, 5, deterministic=True)
    assert data == original
    assert repaired['status'] == 'candidate_with_gaps' and repaired['minimum_repair']['added'] == 1
    assert not repaired['removals'] and repaired['additions'][:-1] == additions
    last = repaired['additions'][-1]
    assert (last['shift_id'], last['participant']['person_id']) == (c['shift_id'], short)
    assert generation.deficit_score(repaired['validation']) == (4, 0, 0)
    job = completed_proposal(h, w, repaired['additions'], generation_options={'mode': 'rebalance'})
    reply = h.command('coordinator', 'generation.apply', {'workspace_id': w['id'], 'job_id': job['id'],
        'reason': 'Save the repaired candidate'}, revision=w['revision'])
    assert reply['reconciliation']['status'] == 'applied'
    draft = h.snapshot(w)
    [trainee] = [p for s in draft['shifts'] for p in s['participants'] if p['person_id'] == seat['person_id']]
    assert trainee['fixed'] == fixed and trainee['supervisor_person_id'] == first['person_id']
    saved = draft_score(draft)
    assert saved['components']['preferences'] == (1 if fixed and not expected_warnings else .5)
    for checked in (partial['validation'], repaired['validation'], evaluate(draft)):
        warnings = [f for f in checked['findings'] if f['code'] == 'LEAD_TURNS_PREFERENCE']
        assert [(f['shift_id'], f['person_id'], f['severity']) for f in warnings] == expected_warnings
    summary = repaired['summary']
    assert score.progress_score(summary['score_before']) == score.progress_score(before)
    assert score.progress_score(summary['score_saved']) == saved
    assert summary['score'] == summary['score_saved']
    assert summary['score_delta'] == round(saved['total'] - before['uncapped_score'], 1)


def test_applied_overtime_pair_replaces_stale_saved_credit(cp_sat_engine, monkeypatch):
    from unittest.mock import Mock

    from apps.api.services import planning
    from .test_autoschedule_backend_audit import drain
    from .test_qualification_mode_hosted import restrict_grant
    from .test_supervision_booking_mode import credits

    h = cp_sat_engine
    typ, trainee, (supervisor, _) = single_trainee_round(h, monkeypatch, limited=False, minimum=2)
    pid = trainee['person_id']
    h.policy({'kind': 'allocation_overtime'}, {'person_id': pid}, severity='advisory')
    restrict_grant(h, extra_first=True)
    w = h.shift(h.workspace(), typ=typ, people=[supervisor])['workspace']
    job = create(h, w, scope('person_ids', pid), generation_options={'mode': 'fill_gaps'})
    assert process_one(h.app.state.engine, settings=h.settings, solver_workers=1)
    with transaction(h.app.state.engine) as db:
        result = db.get(m.Job, job['id']).result
    [addition] = result['additions']
    seat = addition['participant']
    assert seat['person_id'] == pid and seat['overtime'] and seat['supervisor_person_id'] == supervisor['person_id']
    applied = h.command('coordinator', 'generation.apply', {'workspace_id': w['id'], 'job_id': job['id'],
                        'reason': 'Apply the supervised overtime place'}, revision=w['revision'])
    assert applied['reconciliation']['status'] == 'applied'
    drain(h)
    source = h.snapshot(applied['workspace'])
    defaults = source['department']['generation_defaults']
    fresh = evaluate(source)
    [place] = fresh['trainee_places']
    assert fresh['valid'] and place['filled'] == 1 and credits(source) == (1, 1)
    saved = score.schedule_score(source, fresh, defaults)
    assert saved['version'] == score.VERSION == 'score-v17'
    assert all(saved[key] > 0 for key in ('score', 'raw', 'uncapped_score'))

    evaluate_complete = Mock(wraps=planning.evaluate_complete)
    monkeypatch.setattr(planning, 'evaluate_complete', evaluate_complete)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, w['id'])
        original = deepcopy(row.validation)
        assert result['summary']['score_saved'] == saved == original['score']
        assert original['trainee_places'] == [place]
        assert planning.complete_check(original, source, defaults)
        reused = planning.revalidate(db, row, reuse=True, include_internal=True)
        evaluate_complete.assert_not_called()
        assert reused == original and reused['fingerprint'] == source['fingerprint']

        # Keep the manifest and dependencies current so only the score version rejects reuse.
        stale = deepcopy(reused)
        stale['score'].update(score=0.0, raw=0.0, uncapped_score=0.0)
        stale['trainee_places'][0]['filled'] = 0
        assert planning.complete_check(stale, source, defaults)
        stale['score']['version'] = 'score-v16'
        assert not planning.complete_check(stale, source, defaults)
        row.validation = stale

    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, w['id'])
        assert row.validation == stale
        refreshed = planning.revalidate(db, row, reuse=True, include_internal=True)
        evaluate_complete.assert_called_once()
        assert refreshed['fingerprint'] == source['fingerprint']
        assert refreshed['valid'] and refreshed['trainee_places'] == [place]
        assert refreshed['score'] == row.validation['score'] == saved

    current = h.snapshot(applied['workspace'])
    assert current['fingerprint'] == source['fingerprint'] and credits(current) == (1, 1)
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.Workspace, w['id']).validation
        assert planning.complete_check(stored, current, defaults)
        assert stored['valid'] and stored['trainee_places'] == [place]
        assert stored['score'] == saved
