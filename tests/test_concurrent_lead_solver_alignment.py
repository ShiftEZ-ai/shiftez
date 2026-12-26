"""CP-SAT counts a team lead shared by concurrent sessions exactly as the check does (#5052)."""
import copy

import pytest

from packages.domain.cp_sat import generate as cp_sat
from packages.domain.validation import evaluate, finding_observations
from .scheduler_departments import apply
from .test_cancelled_team_lead_safety import (END, EXCESS, START, both_orders, beside_extra_cover, duty_type, end_session,
                                              lead_errors, name_lead, pair, renamed, schedulers, session, with_rule)
from .test_engine_workload_review import policy

IDS = [f'{n}0000000-0000-4000-8000-000000000000' for n in (1, 2, 3)]


def solve(data):
    """The answer with the draft it gives. A disagreement between solver and check is never an answer."""
    data['generation_options'] = {'mode': 'fill_gaps'}
    before = copy.deepcopy(data)
    result = cp_sat(data, 10, workers=1)
    assert data == before
    assert result['status'] not in {'translation_error', 'model_invalid', 'invalid_inputs'}, result
    assert not any(row.get('solver_inconsistency') for row in result.get('tiers', ()))
    return result, apply(data, result)


def leads(draft, sid):
    return [p['person_id'] for p in session(draft, sid)['participants'] if p.get('team_lead')]


def excesses(draft):
    return [f['detail']['scheduled'] for f in lead_errors(evaluate(draft)) if f['message'] == EXCESS]


def lock_with_lead(data, sid):
    name_lead(data, sid)
    session(data, sid)['locked'] = True


@both_orders
@pytest.mark.parametrize('maximum', [1, 2])
def test_a_locked_lead_who_may_not_lead_uses_a_place_of_the_maximum(h, first, maximum):
    """The person on the locked session leads it without qualifying: no cover for the minimum, one of the maximum."""
    data, locked, movable = pair(h, first)
    qualified = h.seed['people'][1]
    with_rule(data, session(data, locked)['assignment_type_id'], [qualified], maximum=maximum)
    lock_with_lead(data, locked)
    result, draft = solve(data)
    assert not excesses(draft)
    if maximum == 2:
        assert leads(draft, movable) == [qualified]
        assert {f['code'] for f in lead_errors(evaluate(draft))} == {'LEAD_NOT_QUALIFIED'}  # the locked one, as before
        return
    # One lead at most and the place is taken by somebody who does not count: the minimum cannot be met.
    assert leads(draft, movable) == [] and not result.get('additions')
    if movable < locked:  # The movable session reports the group: its own staffing stays strict.
        assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
    else:  # The locked session reports it: a kept gap, named and never hidden.
        assert result['status'] == 'candidate_with_gaps'
        assert 'LEAD_GAP' in {f['code'] for f in lead_errors(result['validation'])}


@pytest.mark.parametrize('movable_at', [0, 2], ids=['movable-reports', 'locked-reports'])
@pytest.mark.parametrize('minimum', [0, 1])
def test_two_locked_leads_over_the_maximum_never_gain_a_third(h, movable_at, minimum):
    people = h.seed['people']
    typ = duty_type(h)
    w = h.workspace()
    for service, pid in enumerate(people[:2]):
        w = h.shift(w, START, END, typ=typ, people=[pid], service=service)['workspace']
    w = h.shift(w, START, END, typ=typ, people=[people[2]], location=1)['workspace']
    data = h.snapshot(w)
    at = {row['participants'][0]['person_id']: row['id'] for row in data['shifts']}
    ids = [i for n, i in enumerate(IDS) if n != movable_at]
    data = renamed(data, {at[people[0]]: ids[0], at[people[1]]: ids[1], at[people[2]]: IDS[movable_at]})
    with_rule(data, typ, [people[2]], minimum=minimum, maximum=1)
    for sid in ids:
        lock_with_lead(data, sid)
    assert excesses(data) == [2]
    result, draft = solve(data)
    assert not leads(draft, IDS[movable_at])
    assert excesses(draft) == [2]  # Kept as it was, still reported, never one more.
    if movable_at == 0:
        assert result['status'] == 'requirements_conflict'


def empty_extra(h, first, *, people=None):
    """Only extra cover without anybody: the ordinary session beside it is cancelled."""
    data, extra, ordinary = beside_extra_cover(h, first)
    if people:
        with_rule(data, session(data, extra)['assignment_type_id'], people)
    end_session(data, ordinary)
    return data, extra, ordinary


def offer_overtime(data, *people):
    """The named people, and nobody else, may be placed on extra cover."""
    for n, pid in enumerate(people):
        offer = policy(data, {'kind': 'allocation_overtime'}, {'person_id': pid}, severity='advisory')
        offer['id'] = f'00000000-0000-4000-8000-0000000000c{n}'
        data['policies'].append(offer)


@both_orders
@schedulers
def test_extra_cover_nobody_takes_needs_no_lead(h, first, scheduler):
    data, extra, _ = empty_extra(h, first)
    data['generation_options'] = {'mode': 'fill_gaps'}
    result = scheduler(data)
    assert result['status'] == 'candidate_feasible', (result['status'], result.get('solver_status'))
    draft = apply(data, result)
    assert session(draft, extra)['participants'] == [] and evaluate(draft)['valid']
    # The missing lead stays visible as advice.
    assert [f['severity'] for f in finding_observations(evaluate(draft)) if f['code'] == 'LEAD_GAP'] == ['warning']


def test_several_empty_extra_cover_sessions_need_no_lead_together(h):
    data, extra, ordinary = beside_extra_cover(h, 'cancelled-first')
    other = session(data, ordinary)
    other.update(type_snapshot=copy.deepcopy(session(data, extra)['type_snapshot']), participants=[])
    result, draft = solve(data)
    assert result['status'] == 'candidate_feasible' and not result['additions']
    # One person on either session brings the must back at once.
    pid = h.seed['people'][2]
    offer_overtime(data, pid)
    result, draft = solve(data)
    assert result['status'] == 'candidate_feasible' and not result['additions']  # They may not lead, so they may not come.
    with_rule(data, other['assignment_type_id'], [pid])
    offer_overtime(data, pid)
    result, draft = solve(data)
    assert result['status'] == 'candidate_feasible'
    placed = [row['participant'] for row in result['additions']]
    assert placed and all(row['person_id'] == pid for row in placed) and any(row['team_lead'] for row in placed)


@both_orders
def test_the_first_person_on_extra_cover_brings_the_mandatory_lead(h, first):
    lead, _, third = h.seed['people']
    # Only somebody who may not lead is offered the overtime: the session stays empty rather than unled.
    data, extra, _ = empty_extra(h, first, people=[lead])
    offer_overtime(data, third)
    result, draft = solve(data)
    assert result['status'] == 'candidate_feasible' and session(draft, extra)['participants'] == []
    offer_overtime(data, third, lead)
    result, draft = solve(data)
    assert result['status'] == 'candidate_feasible' and leads(draft, extra) == [lead]
    assert evaluate(draft)['valid']


@both_orders
@pytest.mark.parametrize('taken', ['ordinary', 'extra', 'locked-extra', 'not-open'])
def test_a_group_with_anybody_on_it_still_must_have_its_lead(h, first, taken):
    """Nobody here may lead, so every group that needs a lead has no answer."""
    data, extra, ordinary = beside_extra_cover(h, first, seated=taken in {'extra', 'locked-extra'})
    with_rule(data, session(data, extra)['assignment_type_id'], [h.seed['people'][2]])
    row = session(data, ordinary)
    if taken == 'ordinary':  # Full, so nobody who may lead can join.
        row['type_snapshot'] = copy.deepcopy(row['type_snapshot'])
        row['type_snapshot']['definition']['requirements'][0]['maximum'] = 1
    else:
        row.update(type_snapshot=copy.deepcopy(session(data, extra)['type_snapshot']), participants=[])
        if taken == 'not-open':
            session(data, extra)['type_snapshot']['definition']['extra_cover_unfilled'] = 'gap'
    session(data, extra)['locked'] = taken == 'locked-extra'
    result, draft = solve(data)
    assert result['status'] != 'candidate_feasible'
    assert 'LEAD_GAP' in {f['code'] for f in lead_errors(evaluate(draft))}
