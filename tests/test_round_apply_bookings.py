"""A kept booking reserves its hours across solver translation and Apply."""
from datetime import datetime
from uuid import uuid4

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.worker.main import recover_checkpoint_candidate
from packages.domain.cp_sat import generate
from packages.domain.fill_priority import RoundBookings
from packages.domain.time import aware
from .clock_support import freeze_clock
from .test_allocation_quality import (addition, assert_round_apply, rank_counts, relief_ranks,
                                      single_trainee_round)
from .test_generation_apply_scale import completed_proposal
from .test_participation_segments import at
from .test_rule_catalogue_api import approve, propose
from .test_team_lead import lead_type


def historical_short_pair(h, typ, seat, supervisors):
    """Current commands reject partial bookings. Keep an existing one visible as a validation error."""
    from sqlalchemy import select

    created = h.shift(h.workspace(), typ=typ, people=[*supervisors, {**seat, 'end': at('12:00'), 'segments': []}])
    with transaction(h.app.state.engine, write=True) as db:
        row = db.scalar(select(m.Assignment).where(
            m.Assignment.shift_id == created['shift_id'], m.Assignment.person_id == seat['person_id']))
        row.end = aware(seat['end'])
        row.segments = seat.get('segments', [])
    return created


def check_selection(h, workspace, offered, counts, *, subset=False, removals=(), historical=False):
    job = completed_proposal(h, workspace, offered, removals, generation_options={'mode': 'fill_gaps'})
    with transaction(h.app.state.engine) as db:
        launch = db.get(m.Job, job['id']).input_snapshot
    selected = offered[:-1] if subset else offered
    recovered = recover_checkpoint_candidate(launch, {'checkpointed': True, 'additions': selected,
                                                        'removals': list(removals)})
    if historical:
        assert recovered['status'] == 'candidate_with_gaps'
        assert {f['code'] for f in recovered['validation']['findings'] if f['severity'] == 'error'} == {
            'FULL_ASSIGNMENT_REQUIRED'}
    else:
        assert recovered['status'] == 'candidate_feasible', recovered['validation']['findings']
    expected = recovered['allocation_quality']
    assert rank_counts(expected) == {10: counts}
    assert expected[0]['decision'] == ('over_limit' if counts[0] > counts[1] else 'passed')
    assert_round_apply(h, workspace, job, offered, expected, subset=subset, removals=removals)


def promotion_workspace(h, monkeypatch):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    high, low, _ = h.seed['people']
    ranks = relief_ranks(high, low)
    for row in ranks:
        row['where'] = {'conditions': [{'field': 'location_ids', 'values': h.seed['locations'][:1]}]}
    approve(h, propose(h, 'allocation_order', ranks, catalogue_version=2)['record'])
    early = h.configure('assignment_types', {'name': 'Early target', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'target': 1, 'to_minute': 120}]}})['record']['id']
    led = lead_type(h, requirements=[{'minimum': 1, 'maximum': 1}])
    first = h.shift(h.workspace(), typ=early, people=[])
    peer = h.shift(first['workspace'], at('10:00'), at('12:00'), typ=led, location=1, people=[high])
    return peer['workspace'], first['shift_id'], peer['shift_id']


def test_replacement_and_new_suggestion_do_not_inherit_protection():
    incumbent, suggested = str(uuid4()), str(uuid4())
    old = {'id': 'old', 'person_id': incumbent, 'start': at('08:00'), 'end': at('12:00')}
    duty = {'id': 'duty', 'locked': False, 'participants': [old]}
    launch = {'workspace': {}, 'focus_ids': ['duty'], 'shifts': [duty], 'generation_options': {'mode': 'fill_gaps'}}
    replacement = {**old, 'start': at('10:00')}
    new = {**old, 'id': 'new', 'person_id': suggested}
    saved = {**launch, 'shifts': [{**duty, 'participants': [replacement, new]}]}
    trial = {**saved, '_round_launch': (launch, launch, {'old'})}
    assert not RoundBookings(trial, launch).kept
    assert set(RoundBookings(saved, saved).kept) == {('duty', incumbent), ('duty', suggested)}


@pytest.mark.parametrize('case', ['full', 'subset', 'filled'])
def test_one_off_promotion_keeps_the_booked_hours(h, monkeypatch, case):
    workspace, first, peer = promotion_workspace(h, monkeypatch)
    high, low, _ = h.seed['people']
    launch = h.snapshot(workspace)
    launch['generation_options'] = {'mode': 'fill_gaps'}
    result = generate(launch, 10, deterministic=True, workers=1)
    assert result['status'] == 'candidate_feasible', result
    [promotion] = [a for a in result['additions'] if a['shift_id'] == peer]
    [removed] = result['removals']
    assert promotion['participant']['team_lead'] and promotion['participant']['person_id'] == high
    assert promotion['participant']['id'] == removed['assignment_id']
    placed = addition(next(s for s in launch['shifts'] if s['id'] == first), low)
    offered = [promotion] + ([placed] if case != 'full' else [])
    if case != 'filled':
        check_selection(h, workspace, offered, (1, 0), subset=case == 'subset', removals=[removed])
    else:
        job = completed_proposal(h, workspace, offered, [removed], generation_options={'mode': 'fill_gaps'})
        reply = h.command('coordinator', 'generation.apply', {'workspace_id': workspace['id'], 'job_id': job['id'],
                          'reason': 'Cover both duties'}, revision=workspace['revision'])
        receipt = reply['reconciliation']
        assert receipt['status'] == 'applied' and rank_counts(receipt['allocation_quality']) == {10: (1, 1)}
        a, b = sorted(h.snapshot(workspace)['shifts'], key=lambda s: s['start'])
        assert [p['person_id'] for p in a['participants']] == [low]
        assert [(p['person_id'], p['team_lead']) for p in b['participants']] == [(high, True)]


@pytest.mark.parametrize('case', ['full', 'subset', 'filled', 'proposed_peer'])
def test_short_pair_counts_when_another_duty_touches_it(h, monkeypatch, case):
    typ, seat, (first, second) = single_trainee_round(h, monkeypatch)
    seat.update(end=at('10:00'), fixed=True)
    w = historical_short_pair(h, typ, seat, [first])['workspace']
    peer = {'person_id': seat['person_id'], 'start': at('10:00'), 'end': at('12:00'), 'fixed': True}
    b = h.shift(w, at('10:00'), at('12:00'), location=1, people=[] if case == 'proposed_peer' else [peer])
    c = h.shift(b['workspace'], at('14:00'), at('18:00'), typ=typ, people=[])
    offered = [{'shift_id': c['shift_id'], 'participant': {**second, 'fixed': False,
                'start': at('14:00'), 'end': at('18:00')}}]
    if case == 'proposed_peer':
        offered.append({'shift_id': b['shift_id'], 'participant': {**peer, 'fixed': False}})
    if case in ('subset', 'filled'):
        offered.append({'shift_id': c['shift_id'], 'participant': {**seat, 'fixed': False,
            'start': at('14:00'), 'end': at('18:00'), 'supervisor_person_id': second['person_id']}})
    check_selection(h, c['workspace'], offered, (2, 2 if case == 'filled' else 1),
                    subset=case == 'subset', historical=True)
