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
from .test_stored_check_after_apply import assert_check_current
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
        assert_check_current(h, reply['workspace'])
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


@pytest.mark.parametrize('count', ['places', 'distinct_trainees'])
@pytest.mark.parametrize('absent', ['trainee', 'supervisor'])
@pytest.mark.parametrize('case', ['full', 'subset', 'filled'])
def test_unavailable_pair_cannot_fill_another_duty(h, monkeypatch, count, absent, case):
    from packages.domain.proposal_reconciliation import overlay
    from packages.domain.score import schedule_score
    from packages.domain.validation import evaluate
    from .test_allocation_quality import measured_orders

    typ, seat, (first, second) = single_trainee_round(h, monkeypatch, count=count)
    a = h.shift(h.workspace(), typ=typ, people=[first, {**seat, 'fixed': True}])
    c = h.shift(a['workspace'], at('14:00'), at('18:00'), typ=typ, people=[])
    w = c['workspace']
    offered = [{'shift_id': c['shift_id'], 'participant': {**p, 'fixed': False,
                'start': at('14:00'), 'end': at('18:00')}} for p in
               (second, {**seat, 'supervisor_person_id': second['person_id']})]
    if case == 'full':
        offered.pop()
    job = completed_proposal(h, w, offered, generation_options={'mode': 'fill_gaps'})
    with transaction(h.app.state.engine) as db:
        launch = db.get(m.Job, job['id']).input_snapshot
    partial = {'checkpointed': True, 'additions': offered[:1], 'removals': []}
    initial = recover_checkpoint_candidate(launch, partial)['allocation_quality']
    assert rank_counts(initial) == {10: (2, 1)} and initial[0]['decision'] == 'over_limit'

    pid = (seat if absent == 'trainee' else first)['person_id']
    h.command('coordinator', 'availability.record', {'person_id': pid, 'kind': 'recorded_leave',
        'start': at('08:00'), 'end': at('12:00'), 'private_reason': 'Synthetic morning absence'})
    w = h.detail(w)['workspace']
    current = h.snapshot(w)
    filled = case == 'filled'
    selected = {**partial, 'additions': offered if filled else offered[:1]}
    trial = overlay(current, selected, range(len(selected['additions'])), [])
    expected = measured_orders(trial, source=launch)
    assert rank_counts(expected) == {10: (1, int(filled))}
    assert expected[0]['decision'] == ('passed' if filled else 'over_limit')
    rebuilt = recover_checkpoint_candidate({**current, 'generation_options': launch['generation_options']}, selected)
    assert rebuilt['status'] == 'candidate_with_gaps' and rebuilt['allocation_quality'] == expected
    checked = evaluate(trial)
    assert checked['trainee_places'][0]['filled'] == int(filled)
    assert schedule_score(trial, checked, {'allocation_order': 'weighted'})['components']['preferences']['value'] == int(filled)
    assert_round_apply(h, w, job, offered, expected, subset=case == 'subset')
    for result in (evaluate(current), rebuilt['validation'], evaluate(h.snapshot(w))):
        assert any(f['code'] == 'UNAVAILABLE' and f['severity'] == 'error' and f['shift_id'] == a['shift_id']
                   and f['person_id'] == pid for f in result['findings'])


@pytest.mark.parametrize('case', ['full', 'subset', 'filled', 'uncapped'])
def test_unavailable_fixed_person_still_occupies_a_capped_seat(h, monkeypatch, case):
    from packages.domain.validation import evaluate
    from .test_allocation_quality import order_line
    from .test_rule_catalogue_api import person

    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    ranked, fixed, other = h.seed['people']
    where = {'conditions': [{'field': 'service_ids', 'values': h.seed['services'][1:2]}]}
    rule = order_line(0, who=person(ranked), where=where)
    approve(h, propose(h, 'allocation_order', [rule], catalogue_version=2)['record'])
    h.policy({'kind': 'restriction'}, {'person_id': other, 'service_ids': h.seed['services'][:1]})
    requirement = {'minimum': 1}
    if case != 'uncapped':
        requirement['maximum'] = 1
    typ = h.configure('assignment_types', {'name': 'Ranked seat', 'starts_on': '2020-01-01',
        'definition': {'requirements': [requirement]}})['record']['id']
    a = h.shift(h.workspace(), typ=typ, people=[{'person_id': fixed, 'fixed': True,
                'start': at('08:00'), 'end': at('12:00')}])
    b = h.shift(a['workspace'], typ=typ, people=[], location=1, service=1)
    w = b['workspace']
    filled = case == 'filled'
    offered = [{'shift_id': b['shift_id'], 'participant': {'person_id': ranked if filled else other,
                'start': at('08:00'), 'end': at('12:00')}}]
    if case == 'subset':
        later = h.shift(w, at('14:00'), at('16:00'), people=[])
        w = later['workspace']
        offered.append({'shift_id': later['shift_id'], 'participant': {
            'person_id': ranked, 'start': at('14:00'), 'end': at('16:00')}})
    options = {'mode': 'fill_gaps'}
    job = completed_proposal(h, w, offered, generation_options=options)
    h.command('coordinator', 'availability.record', {'person_id': fixed, 'kind': 'recorded_leave',
        'start': at('08:00'), 'end': at('12:00'), 'private_reason': 'Synthetic absence'})
    w = h.detail(w)['workspace']
    current = h.snapshot(w)
    rebuilt = recover_checkpoint_candidate({**current, 'generation_options': options},
        {'checkpointed': True, 'additions': offered[:1], 'removals': []})
    expected = rebuilt['allocation_quality']
    assert rank_counts(expected) == {10: (int(case != 'uncapped'), int(filled))}
    assert expected[0]['decision'] == ('over_limit' if case in ('full', 'subset') else 'passed')
    assert_round_apply(h, w, job, offered, expected, subset=case == 'subset')
    for checked in (evaluate(current), rebuilt['validation'], evaluate(h.snapshot(w))):
        assert any(f['code'] == 'UNAVAILABLE' and f['severity'] == 'error' and f['shift_id'] == a['shift_id']
                   and f['person_id'] == fixed for f in checked['findings'])


@pytest.mark.parametrize('count', ['places', 'distinct_trainees'])
def test_open_place_needs_the_eligible_member_of_the_pair(h, monkeypatch, count):
    from .test_allocation_quality import measured_orders, supervised_round

    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    trainee, supervisor, other = h.seed['people']
    typ, _ = supervised_round(h, 0, count=count)
    seat = {'start': at('08:00'), 'end': at('12:00'), 'fixed': True}
    w = h.shift(h.workspace(), typ=typ, people=[
        {**seat, 'person_id': supervisor, 'participation': 'supervisor'},
        {**seat, 'person_id': trainee, 'participation': 'trainee', 'supervisor_person_id': supervisor}])['workspace']
    assert rank_counts(measured_orders(h.snapshot(w))) == {10: (1, 1)}
    for pid in (trainee, other):
        h.command('coordinator', 'availability.record', {'person_id': pid, 'kind': 'recorded_leave',
            'start': seat['start'], 'end': seat['end'], 'private_reason': 'Synthetic absence'})
        [review] = measured_orders(h.snapshot(w))
        if pid == trainee:
            assert rank_counts([review]) == {10: (1, 0)} and review['decision'] == 'over_limit'
        else:
            assert review['decision'] == 'missing_measurement' and review['worst_row'] is None
