"""Continuity compilation uses candidate seats on editable sessions and booked seats elsewhere."""
from ortools.sat.python import cp_model
import pytest

from packages.domain import validation
from packages.domain.supervision_continuity import add_supervision_continuity_constraints
from tests.test_autosched_supervisor_score_p0 import supervisor_snapshot


def _snapshot(days):
    data, _ = supervisor_snapshot(days=days)
    policy, = data['policies']
    policy['revision'] = 1
    policy['definition'].update(severity='mandatory', rule={
        'kind': 'supervision_continuity', 'minimum_pairings': 4, 'same_supervisor': False,
    })
    return data


@pytest.mark.parametrize('conflict', [False, True])
def test_only_possible_pairings_reach_policy_checks_but_all_commitments_count(monkeypatch, conflict):
    data = _snapshot(8)
    history, fixed, explicit, named, unpaired, duplicate, absent, unrelated = data['shifts']
    data['workspace']['starts_on'] = '2026-10-05'
    data['rotations'] = [{'person_id': 'a', 'starts_on': '2026-10-01', 'ends_on': '2026-10-12'}]
    data['continuity_history'] = [data['shifts'].pop(0)]
    data['focus_ids'] = data['focus_ids'][1:]
    for session in (history, fixed, named, duplicate, absent):
        session['participants'][0]['supervisor_person_id'] = 'b'
    # The first seat controls, even when a later duplicate would change the count.
    duplicate['participants'].insert(0, dict(duplicate['participants'][0], supervisor_person_id=None))
    history['participants'].append(dict(history['participants'][0], supervisor_person_id=None))
    unrelated['participants'].pop(0)
    if conflict:
        data['continuity_history'].append({**history, 'id': 'overlap', 'participants': [history['participants'][1]]})

    model = cp_model.CpModel()
    seats = {(s['id'], p['person_id']): p for s in (explicit, named, unpaired) for p in s['participants']}
    explicit['participants'] = []  # Proposed seats exist only in the solver's map.
    choices = {key: model.new_bool_var(str(key)) for key in seats}
    pair = model.new_bool_var('pair')
    pairings = {('s6', 'a', 'b'): pair, ('s10', 'a', 'b'): model.new_bool_var('absent')}
    checks, probes, strict = [], [], set()
    applies = validation.policy_applies

    def track(view, policy, pid, session, start, end):
        probes.append((pid, session['id']))
        return applies(view, policy, pid, session, start, end)

    monkeypatch.setattr(validation, 'policy_applies', track)
    add_supervision_continuity_constraints(
        model, data, data['shifts'], choices, seats, pairings, set(data['focus_ids']),
        {'s6', 's7', 's8', 's10'}, pytest.fail, strict, {}, False, False,
        lambda: checks.append(len(model.proto.constraints)), pytest.fail,
    )

    assert not model.validate()
    assert checks == [0, 0]
    assert strict == {0}
    constraint, = model.proto.constraints
    assert list(constraint.linear.vars) == [choices['s7', 'a'].index, pair.index]
    assert list(constraint.linear.coeffs) == [1, 1]
    assert constraint.linear.domain[0] == (3 if conflict else 2)
    reference, = data['_solver_provenance'].values()
    assert reference['session_ids'] == ['s5', 's6', 's7']
    assert probes == [('a', 's4'), ('a', 's5'), ('a', 's6'), ('a', 's7')]


@pytest.mark.parametrize('diagnostic', [False, True])
def test_no_pairings_still_enforce_the_window_minimum(diagnostic):
    data = _snapshot(1)
    model = cp_model.CpModel()
    strict, domains, penalties = set(), {}, []
    add_supervision_continuity_constraints(
        model, data, data['shifts'], {}, {}, {}, set(data['focus_ids']), {'s4'},
        lambda var, policy, subject: penalties.append((var.index, subject)),
        strict, domains, diagnostic, True, lambda: None, pytest.fail,
    )
    assert not model.validate()
    assert strict == {0}
    constraint, = model.proto.constraints
    assert constraint.name.startswith('policy:')
    assert domains == ({0: 4} if diagnostic else {})
    assert penalties == ([(0, 'a')] if diagnostic else [])
    assert list(constraint.linear.vars) == ([0] if diagnostic else [])
    assert constraint.linear.domain[0] == 4


@pytest.mark.parametrize('feasibility_only', [False, True])
def test_stepped_advice_prefers_explicit_pairs_to_the_booked_supervisor(feasibility_only):
    data = _snapshot(1)
    policy, = data['policies']
    policy['definition'].update(severity='advisory', rule={
        'kind': 'supervision_continuity', 'period_days': 5, 'fallback_period_days': 10,
        'primary_miss_percent': 40, 'same_supervisor': True,
    })
    trainee, supervisor = data['shifts'][0]['participants']
    trainee['supervisor_person_id'] = 'b'
    model = cp_model.CpModel()
    choice, pair = model.new_bool_var('choice'), model.new_bool_var('pair')
    losses = []
    add_supervision_continuity_constraints(
        model, data, data['shifts'], {('s4', 'a'): choice}, {('s4', 'a'): trainee, ('s4', 'b'): supervisor},
        {('s4', 'a', 'b'): pair}, {'s4'}, {'s4'}, pytest.fail, set(), {}, False, feasibility_only, lambda: None,
        lambda expr, rule, pid: losses.append((cp_model.FlatIntExpr(expr), rule['id'], pid)),
    )
    assert not model.validate()
    if feasibility_only:
        assert not losses and not model.proto.constraints
        return
    loss, = losses
    expr, rule_id, pid = loss
    assert (rule_id, pid) == (policy['id'], 'a')
    assert list(expr.coeffs) == [40, 60]
    assert [v.name for v in expr.vars] == ['advisory_continuity_breach'] * 2
    windows = [c for c in model.proto.constraints if c.enforcement_literal]
    assert [list(c.linear.vars) for c in windows] == [[pair.index]] * 4
