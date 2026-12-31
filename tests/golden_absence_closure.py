"""Golden witness for opt-in absence_closure policies, mandatory-cover gating, and workload-target exclusion."""
from copy import deepcopy
from datetime import date

from packages.domain.recurrence import (
    absence_closure_policy_for,
    automatic_closure_candidates,
    closure_proposal,
    counts_in_workload_targets,
)
from packages.domain.time import local_midnight
from tests.golden_checks import disabled, feasible, register_check, shift, solve
from tests.golden_safety import policy


@register_check
def check_absence_closure(data, ids, spec):
    expected = spec['expect']
    gate = expected['mandatory_cover_gate']
    allow_auto = expected['allow_and_auto_closure']
    workload = expected['workload_target_exclusion']
    robustness = expected['seed_robustness']

    closure_id = ids['closure_policy']
    cover_id = ids['cover_policy']
    p0 = ids[gate['absent_person']]
    p1 = ids[robustness['backup_person']]

    zone = data['organisation']['timezone']
    window_start = local_midnight(date.fromisoformat(str(data['workspace']['starts_on'])), zone)
    window_end = local_midnight(date.fromisoformat(str(data['workspace']['ends_on'])), zone)

    series_shifts = sorted(
        (s for s in data['shifts'] if s.get('series_id') == ids['series']),
        key=lambda row: row['start'],
    )
    assert len(series_shifts) == 2
    monday, wednesday = series_shifts
    assert monday['start'].startswith(gate['absent_day'])
    assert wednesday['start'].startswith(gate['present_day'])

    bindings = {'closure_policy': 0, 'cover_policy': 0}

    # 1. Mandatory-cover gate: with mandatory cover active and block_when_mandatory_cover_affected=True,
    # automatic closure is blocked on Monday.
    resolved = absence_closure_policy_for(data, monday)
    assert resolved is not None and resolved['policy_id'] == closure_id
    assert resolved['allow_closure'] is True and resolved['auto_close'] is True
    assert resolved['block_when_mandatory_cover_affected'] is True
    assert resolved['mandatory_cover_block_scope'] == expected['mandatory_cover_scope']
    assert resolved['exclude_from_workload_targets'] is True

    assert automatic_closure_candidates(data) == []
    gated_proposal = closure_proposal(data, window_start, window_end)
    [gated_item] = [item for item in gated_proposal if item['shift_id'] == monday['id']]
    assert gated_item['closure_allowed'] is True
    assert gated_item['auto_close_eligible'] is False
    assert any(req['kind'] == 'cover' and req['rule_id'] == cover_id for req in gated_item['required_by'])
    bindings['cover_policy'] += 1

    # Counterfactual A: disabling block_when_mandatory_cover_affected allows auto-closure even with cover active.
    override_cover = deepcopy(data)
    policy(override_cover, closure_id)['definition']['rule']['block_when_mandatory_cover_affected'] = False
    override_candidates = automatic_closure_candidates(override_cover)
    assert [c['shift_id'] for c in override_candidates] == [monday['id']]
    bindings['closure_policy'] += 1

    # Counterfactual B: disabling mandatory cover policy also unblocks auto-closure.
    no_cover = disabled(data, cover_id)
    unblocked = automatic_closure_candidates(no_cover)
    assert [c['shift_id'] for c in unblocked] == [monday['id']]
    [candidate] = unblocked
    assert candidate['closure_policy_id'] == closure_id
    assert any(src['person_id'] == p0 and src['source_kind'] == allow_auto['source_kind']
               for src in candidate['source_absences'])
    bindings['cover_policy'] += 1

    # 2. allow_closure and auto_close toggles.
    proposal_only = deepcopy(no_cover)
    policy(proposal_only, closure_id)['definition']['rule']['auto_close'] = False
    assert automatic_closure_candidates(proposal_only) == []
    [manual_item] = [item for item in closure_proposal(proposal_only, window_start, window_end)
                     if item['shift_id'] == monday['id']]
    assert manual_item['closure_allowed'] is True
    assert manual_item['auto_close_eligible'] is False
    assert manual_item['selected'] is True
    bindings['closure_policy'] += 1

    disallowed = deepcopy(no_cover)
    policy(disallowed, closure_id)['definition']['rule']['allow_closure'] = False
    assert automatic_closure_candidates(disallowed) == []
    [denied_item] = [item for item in closure_proposal(disallowed, window_start, window_end)
                     if item['shift_id'] == monday['id']]
    assert denied_item['closure_allowed'] is False
    assert denied_item['auto_close_eligible'] is False
    assert denied_item['selected'] is False
    bindings['closure_policy'] += 1

    # 3. exclude_from_workload_targets toggle for closed sessions.
    closed_excluded = deepcopy(no_cover)
    closed_monday = shift(closed_excluded, monday['id'])
    closed_monday['cancelled'] = True
    closed_monday['cancellation_reason'] = 'Closed by absence_closure policy'
    closed_monday['closure_policy_id'] = closure_id
    closed_monday['auto_closed'] = True
    closed_monday['closure_source_absences'] = candidate['source_absences']
    assert counts_in_workload_targets(closed_excluded, closed_monday) is workload['excluded_by_default']
    assert counts_in_workload_targets(closed_excluded, shift(closed_excluded, wednesday['id'])) is True

    closed_counted = deepcopy(closed_excluded)
    policy(closed_counted, closure_id)['definition']['rule']['exclude_from_workload_targets'] = False
    assert counts_in_workload_targets(closed_counted, shift(closed_counted, monday['id'])) is workload['counted_when_disabled']
    bindings['closure_policy'] += 1

    # 4. Seed robustness across canonical CP-SAT solver:
    # - When mandatory cover blocks closure, Monday stays open and solver assigns backup p1.
    # - When Monday is closed under absence_closure (cover disabled), solver leaves Monday closed and keeps p0 on Wednesday.
    for seed in robustness['seeds']:
        gated_result = solve(data, seed)
        assert gated_result['solver_status'] in ('OPTIMAL', 'FEASIBLE'), gated_result
        gated_applied = feasible(data, gated_result)
        assert [p['person_id'] for p in shift(gated_applied, monday['id'])['participants']] == [p1]
        assert [p['person_id'] for p in shift(gated_applied, wednesday['id'])['participants']] == [p0]

        closed_result = solve(closed_excluded, seed)
        assert closed_result['solver_status'] in ('OPTIMAL', 'FEASIBLE'), closed_result
        closed_applied = feasible(closed_excluded, closed_result)
        assert shift(closed_applied, monday['id'])['cancelled'] is True
        assert shift(closed_applied, monday['id'])['participants'] == []
        assert [p['person_id'] for p in shift(closed_applied, wednesday['id'])['participants']] == [p0]

    return {
        'assertions': {
            'mandatory_cover_gate',
            'allow_and_auto_closure',
            'workload_target_exclusion',
            'seed_robustness',
        },
        'bindings': bindings,
    }
