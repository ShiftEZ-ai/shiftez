"""Trainee coverage uses attendance, while conflicts use the entire reservation."""
from copy import deepcopy

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.worker.main import process_one, recover_checkpoint_candidate
from packages.domain import cp_sat, score
from packages.domain.proposal_reconciliation import overlay
from packages.domain.validation import evaluate
from .test_allocation_quality import measured_orders, rank_counts, single_trainee_round
from .test_generation_population import create, scope
from .test_participation_segments import at
from .test_round_apply_bookings import check_selection, historical_short_pair
from .test_round_saved_score import preferences


def extra_supervisor(h):
    third = h.configure('people', {'display_name': 'Synthetic supervisor'})['record']['id']
    person = {'person_id': third, 'starts_on': '2020-01-01'}
    h.command('coordinator', 'membership.create', {**person, 'category_id': h.seed['category']})
    h.command('credentialer', 'eligibility.create', {**person, 'service_id': h.seed['services'][0]})
    h.command('credentialer', 'grant.create', {**person, 'capability_id': h.seed['supervisor_capability'],
                                               'evidence': 'Synthetic supervision qualification'})
    return third


def test_plain_supervisor_relink_keeps_time(h, monkeypatch):
    typ, seat, (first, second) = single_trainee_round(h, monkeypatch)
    third = extra_supervisor(h)
    w = h.shift(h.workspace(), typ=typ, people=[first, second, seat])['workspace']
    a = h.snapshot(w)['shifts'][0]
    w = h.shift(w, typ=typ, location=1, people=[{**first, 'person_id': third}])['workspace']
    old = next(p for p in a['participants'] if p['person_id'] == seat['person_id'])
    linked = {'shift_id': a['id'], 'participant': {**old, 'supervisor_person_id': second['person_id']}}
    removed = {'shift_id': a['id'], 'person_id': old['person_id'], 'assignment_id': old['id']}
    # The link itself may change in plain fill-gaps. The third place still overlaps.
    check_selection(h, w, [linked], (2, 1), removals=[removed])


@pytest.mark.parametrize('peer', ['kept', 'proposed'])
def test_short_trainee_solver_and_apply(cp_sat_engine, monkeypatch, peer):
    h = cp_sat_engine
    typ, seat, (first, _) = single_trainee_round(h, monkeypatch)
    seat.update(fixed=True, end=at('10:00'))
    a = historical_short_pair(h, typ, seat, [first])
    pid = seat['person_id']
    b = h.shift(a['workspace'], at('10:00'), at('12:00'), location=1, people=[pid] if peer == 'kept' else [])
    w = b['workspace']
    if peer == 'kept':
        w = h.shift(w, at('14:00'), at('16:00'), people=[])['workspace']
    job = create(h, w, scope('person_ids', pid), generation_options={'mode': 'fill_gaps'})
    assert process_one(h.app.state.engine, settings=h.settings, solver_workers=1)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job['id'])
        launch, result = row.input_snapshot, row.result
    assert result['status'] == 'candidate_with_gaps', result
    assert {f['code'] for f in result['validation']['findings'] if f['severity'] == 'error'} == {
        'FULL_ASSIGNMENT_REQUIRED'}
    [change] = result['additions']
    assert change['participant']['person_id'] == pid
    assert (change['shift_id'] == b['shift_id']) == (peer == 'proposed')
    assert not result['removals']
    expected = result['allocation_quality']
    assert rank_counts(expected) == {10: (1, 1)}
    recovered = recover_checkpoint_candidate(launch, {'checkpointed': True, 'additions': [change]})
    assert recovered['allocation_quality'] == expected
    reply = h.command('coordinator', 'generation.apply', {'workspace_id': w['id'], 'job_id': job['id'],
        'reason': 'Apply adjacent bookings'}, revision=w['revision'])
    receipt = reply['reconciliation']
    assert receipt['status'] == 'applied' and receipt['allocation_quality'] == expected
    saved = h.snapshot(w)
    assert rank_counts(measured_orders(saved)) == {10: (1, 1)}
    assert {f['code'] for f in evaluate(saved)['findings'] if f['severity'] == 'error'} == {
        'FULL_ASSIGNMENT_REQUIRED'}


def test_worker_short_pair_refuses_open_place_then_applies_both(cp_sat_engine, monkeypatch):
    h = cp_sat_engine
    typ, seat, (first, second) = single_trainee_round(h, monkeypatch)
    pid, supervisor = seat['person_id'], second['person_id']
    seat.update(fixed=True, end=at('10:00'))
    a = historical_short_pair(h, typ, seat, [first])
    b = h.shift(a['workspace'], at('10:00'), at('12:00'), location=1, people=[pid])
    c = h.shift(b['workspace'], at('14:00'), at('18:00'), typ=typ, people=[])
    w = c['workspace']
    before = h.snapshot(w)
    job = create(h, w, scope('person_ids', pid, supervisor), generation_options={'mode': 'fill_gaps'})
    assert process_one(h.app.state.engine, settings=h.settings, solver_workers=1)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job['id'])
        launch, result = row.input_snapshot, row.result
    assert result['status'] == 'candidate_with_gaps' and not result['removals']
    assert result['solver_status'] in ('OPTIMAL', 'FEASIBLE')
    additions = result['additions']
    assert {a['shift_id'] for a in additions} == {c['shift_id']}
    assert sorted(a['participant']['person_id'] for a in additions) == sorted([pid, supervisor])
    assert rank_counts(result['allocation_quality']) == {10: (2, 2)}
    [index] = [i for i, a in enumerate(additions) if a['participant']['person_id'] == supervisor]
    recovered = recover_checkpoint_candidate(launch, {'checkpointed': True, 'additions': [additions[index]]})
    assert rank_counts(recovered['allocation_quality']) == {10: (2, 1)}
    payload = {'workspace_id': w['id'], 'job_id': job['id'], 'reason': 'Check the second supervised duty'}
    held = h.command('coordinator', 'generation.apply', {**payload, 'addition_indexes': [index]},
                     revision=w['revision'])
    receipt = held['reconciliation']
    assert held['proposal_retained'] and receipt['status'] == 'allocation_quality_held'
    assert receipt['addition_indexes'] == receipt['removal_indexes'] == []
    assert receipt['allocation_quality'] == recovered['allocation_quality']
    assert h.snapshot(w) == before
    reply = h.command('coordinator', 'generation.apply', payload, revision=w['revision'])
    assert reply['reconciliation']['status'] == 'applied'
    assert reply['reconciliation']['allocation_quality'] == result['allocation_quality']
    saved = h.snapshot(w)
    assert rank_counts(measured_orders(saved)) == {10: (2, 2)}
    assert {f['code'] for f in evaluate(saved)['findings'] if f['severity'] == 'error'} == {
        'FULL_ASSIGNMENT_REQUIRED'}


def test_segmented_trainee_keeps_break_and_short_end(h, monkeypatch):
    typ, seat, (first, second) = single_trainee_round(h, monkeypatch)
    pid = seat['person_id']
    seat.update(end=at('10:00'), segments=[{'start': at('08:00'), 'end': at('08:30')},
                                          {'start': at('09:00'), 'end': at('10:00')}])
    second['segments'] = [{'start': at('08:00'), 'end': at('10:00')}, {'start': at('11:00'), 'end': at('12:00')}]
    a = historical_short_pair(h, typ, seat, [first, second])
    b = h.shift(a['workspace'], at('10:00'), at('12:00'), location=1,
                people=[{'person_id': pid, 'start': at('10:00'), 'end': at('12:00'), 'fixed': True}])
    launch = h.snapshot(b['workspace'])
    launch.update(generation_options=preferences('fill_gaps'), generation_defaults=preferences('fill_gaps'))
    result = cp_sat.generate(launch, 10, deterministic=True, workers=1)
    assert result['status'] == 'candidate_with_gaps', result
    assert {f['code'] for f in result['validation']['findings'] if f['severity'] == 'error'} == {
        'FULL_ASSIGNMENT_REQUIRED'}
    assert result['compiled_component_values']['preferences'] == .5
    assert result['objective_components']['preferences']['value'] == .5
    # Only rebalance can remove the short seat. Reinstating it must preserve both segments.
    launch = {**launch, 'generation_options': preferences('rebalance')}
    duty, peer = sorted(launch['shifts'], key=lambda s: s['start'])
    original = next(p for p in duty['participants'] if p['person_id'] == pid)
    removal = {'shift_id': duty['id'], 'person_id': pid, 'assignment_id': original['id']}
    empty = overlay(launch, {'removals': [removal]}, [], [0])
    assert rank_counts(measured_orders(empty, source=launch)) == {10: (2, 0)}
    # A movable seat without segments would be rebuilt for all four hours.
    whole = deepcopy(launch)
    for shift in whole['shifts']:
        for p in shift['participants']:
            p['segments'] = []
    assert measured_orders(empty, source=whole)[0]['decision'] == 'missing_measurement'
    for start, end in [('09:59', '12:00'), ('08:30', '09:00')]:
        peer.update(start=at(start), end=at(end))
        peer['participants'][0].update(start=at(start), end=at(end))
        check = evaluate(launch)
        assert any(f['code'] == 'TIME_OVERLAP' for f in check['findings'])
        assert 'allocation_rounds' not in check
        assert score.schedule_score(launch, check)['components']['preferences']['value'] is None


def test_worker_promotion_subset_refuses_then_full_proposal_applies(cp_sat_engine, monkeypatch):
    from .test_round_apply_bookings import promotion_workspace

    h = cp_sat_engine
    w, first, peer = promotion_workspace(h, monkeypatch)
    high, low, other = h.seed['people']
    h.command('coordinator', 'availability.record', {'person_id': other, 'kind': 'recorded_leave',
        'start': at('08:00'), 'end': at('12:00'), 'private_reason': 'Synthetic unavailability'})
    before = h.snapshot(w)
    job = create(h, w, generation_options={'mode': 'fill_gaps'})
    assert process_one(h.app.state.engine, settings=h.settings, solver_workers=1)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job['id'])
        result, launch = row.result, row.input_snapshot
    assert result['status'] == 'candidate_feasible', result
    assert {a['shift_id']: a['participant']['person_id'] for a in result['additions']} == {first: low, peer: high}
    [index] = [i for i, a in enumerate(result['additions']) if a['shift_id'] == peer]
    [removed] = result['removals']
    assert result['additions'][index]['participant']['team_lead']
    recovered = recover_checkpoint_candidate(launch, {'checkpointed': True,
        'additions': [result['additions'][index]], 'removals': [removed]})
    assert rank_counts(recovered['allocation_quality']) == {10: (1, 0)}
    payload = {'workspace_id': w['id'], 'job_id': job['id'], 'reason': 'Check the promoted lead'}
    held = h.command('coordinator', 'generation.apply', {**payload, 'addition_indexes': [index]},
                     revision=w['revision'])
    receipt = held['reconciliation']
    assert held['proposal_retained'] and receipt['status'] == 'allocation_quality_held'
    assert receipt['addition_indexes'] == receipt['removal_indexes'] == []
    assert receipt['allocation_quality'] == recovered['allocation_quality']
    assert h.snapshot(w) == before
    reply = h.command('coordinator', 'generation.apply', payload, revision=w['revision'])
    assert reply['reconciliation']['status'] == 'applied'
    assert rank_counts(reply['reconciliation']['allocation_quality']) == {10: (1, 1)}
    saved = {s['id']: s['participants'] for s in h.snapshot(w)['shifts']}
    assert [p['person_id'] for p in saved[first]] == [low]
    assert [(p['person_id'], p['team_lead']) for p in saved[peer]] == [(high, True)]


@pytest.mark.parametrize('case', ['promotion', 'fixed_usual', 'relink', 'historical'])
def test_confirmed_checkpoint_preserves_booking_protection(h, monkeypatch, case):
    from datetime import datetime
    from packages.domain.generation import assignment_fixed
    from packages.domain.proposal_reconciliation import recurring_lead_promotions
    from .clock_support import freeze_clock
    from .test_round_apply_bookings import promotion_workspace
    from .test_round_saved_score import confirmed_run
    from .test_series_reconciliation import materialise, template
    from .test_team_lead import lead_type

    if case == 'promotion':
        w, _, sid = promotion_workspace(h, monkeypatch)
    elif case == 'fixed_usual':
        freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
        led = lead_type(h, requirements=[{'minimum': 1, 'maximum': 1}])
        series = template(h, assignment_type_id=led, definition={
            'timezone': 'Etc/GMT-2', 'anchor': '2026-10-04',
            'days': [{'weekday': 6, 'start_time': '10:00', 'end_time': '12:00'}],
            'service_ids': h.seed['services'][:1], 'default_person_ids': h.seed['people'][:1],
            'usual_assignees_fixed': True})
        w = materialise(h, series)
    else:
        typ, seat, (first, second) = single_trainee_round(h, monkeypatch)
        pid = seat['person_id']
        if case == 'relink':
            h.configure('mentorships', {'person_id': pid, 'mentor_id': second['person_id'],
                'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'strength': 'required'}, role='coordinator')
            h.policy({'kind': 'minimum_cover', 'minimum': 3}, {'assignment_type_id': typ})
            w = h.shift(h.workspace(), typ=typ, people=[first, seat])['workspace']
        else:
            seat.update(fixed=True, end=at('10:00'))
            a = historical_short_pair(h, typ, seat, [first])
            w = h.shift(a['workspace'], at('10:00'), at('12:00'), location=1, people=[])['workspace']
    launch = h.snapshot(w)
    launch['generation_options'] = preferences('fill_gaps')
    if case == 'historical':
        launch['generation_scope'] = scope('person_ids', pid)
    result, witness, recovered = confirmed_run(launch, [])
    if case == 'fixed_usual':
        [duty] = launch['shifts']
        [original] = duty['participants']
        assert assignment_fixed(duty, original)
        assert recurring_lead_promotions(launch, witness) == {original['id']: (0, 0)}
        # The worker refuses even a paired promotion when the removal is fixed.
        assert recovered is None
        return
    assert recovered['status'] == result['status']
    assert recovered['stop_reason'] == 'operator_stop' and not recovered['optimality_proven']
    assert recovered['additions'] == witness['additions'] and recovered['removals'] == witness['removals']
    if case == 'historical':
        assert not recovered['removals'] and recovered['status'] == 'candidate_with_gaps'
        [change] = recovered['additions']
        assert change['participant']['person_id'] == pid and change['shift_id'] != a['shift_id']
        assert {f['code'] for f in recovered['validation']['findings'] if f['severity'] == 'error'} == {
            'FULL_ASSIGNMENT_REQUIRED'}
        assert rank_counts(recovered['allocation_quality']) == {10: (1, 1)}
    else:
        assert recovered['status'] == 'candidate_feasible'
        [removed] = recovered['removals']
        [edit] = [row['participant'] for row in recovered['additions']
                  if row['participant'].get('id') == removed['assignment_id']]
        if case == 'promotion':
            assert removed['shift_id'] == sid and edit['team_lead']
        else:
            assert edit['person_id'] == pid and edit['supervisor_person_id'] == second['person_id']
            assert rank_counts(recovered['allocation_quality']) == {10: (1, 1)}
