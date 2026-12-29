"""Shared team-lead minima must use the same available population as per-duty lines."""
import copy
from datetime import timedelta

import pytest

from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.generation import generate as greedy_generate
from packages.domain import leadership
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations
from tests.test_governed_leadership import activate, line, ordered_line, proposal
from tests.unit_seed import SqliteScenarioPool, fast_shift, fast_workspace


def _preauth(harness):
    for role in ('coordinator', 'approver', 'staff', 'admin'):
        harness.client(role)


@pytest.fixture(scope='module')
def _concurrent_lead_sqlite_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(tmp_path_factory.mktemp('concurrent-lead-on-leave'), template_path, seed,
                              base_setup=_preauth)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def h(_concurrent_lead_sqlite_pool):
    return _concurrent_lead_sqlite_pool.prepare_test()


def _snapshot(h, *, count_scope='concurrent_duties', leave=True, override_reason=None,
              second_lead=False, first_start='2026-10-04T08:00:00+02:00',
              first_end='2026-10-04T12:00:00+02:00', second_start=None, second_end=None):
    lead, alternate, _ = h.seed['people']
    typ = h.configure('assignment_types', {'name': 'Concurrent leave safety duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2}], 'allow_shared_services': True,
                       'shared_duty_reason': 'Synthetic concurrent leave safety'}})['record']
    workspace = fast_workspace(h)
    workspace = fast_shift(h, workspace, typ=typ['id'], start=first_start, end=first_end,
                           people=[{'person_id': lead, 'start': first_start, 'end': first_end}])['workspace']
    second_start = second_start or first_start
    second_end = second_end or first_end
    workspace = fast_shift(h, workspace, typ=typ['id'], start=second_start, end=second_end,
                           people=[{'person_id': alternate, 'start': second_start, 'end': second_end}]
                           if second_lead else [])['workspace']
    requirement = line(typ['id'], [lead, alternate], minimum=1, maximum=1)
    requirement['settings']['team_lead_requirement']['count_scope'] = count_scope
    activate(h, proposal(h, [requirement]))
    data = h.snapshot(workspace)
    first = next(shift for shift in data['shifts']
                 if any(p['person_id'] == lead for p in shift['participants']))
    second = next(shift for shift in data['shifts'] if shift['id'] != first['id'])
    if override_reason:
        first['participants'][0]['override_reason'] = override_reason
    first['participants'][0]['team_lead'] = True
    if second_lead:
        second['participants'][0]['team_lead'] = True
    if leave:
        data['availability'].append({'id': 'synthetic-approved-leave', 'person_id': lead,
                                     'kind': 'approved_leave', 'start': first_start, 'end': first_end})
    return data, first, second, lead, alternate


def _lead_findings(data):
    return [f for f in finding_observations(evaluate(copy.deepcopy(data))) if f['code'] == 'LEAD_GAP']


def test_shared_minimum_excludes_named_lead_on_approved_leave_and_keeps_max_factual(h):
    data, first, _, lead, _ = _snapshot(h)
    findings = _lead_findings(data)
    assert findings and findings[0]['detail']['available'] == 0
    counted = leadership.counts(data, first, first['start'], first['end'])
    assert counted['_groups'][0]['scheduled'] == 1
    assert any(f['code'] == 'UNAVAILABLE' and f['person_id'] == lead
               for f in finding_observations(evaluate(data)))



def test_per_duty_minimum_still_excludes_named_lead_on_approved_leave(h):
    per_duty, _, _, _, _ = _snapshot(h, count_scope='duty')
    assert _lead_findings(per_duty)[0]['detail']['available'] == 0


def test_shared_minimum_accepts_kept_lead_with_typed_leave_override(h):
    data, *_ = _snapshot(h, override_reason='Synthetic approved leave cover')
    assert not _lead_findings(data)
    assert any(f['code'] == 'UNAVAILABLE' and f['severity'] == 'warning'
               for f in finding_observations(evaluate(data)))


def test_shared_minimum_counts_active_second_lead_and_empty_group_stays_safe(h):
    data, first, second, _, alternate = _snapshot(h, second_lead=True)
    findings = _lead_findings(data)
    assert findings and findings[0]['detail']['maximum'] == 1
    assert findings[0]['detail']['scheduled'] == 2
    assert set(findings[0]['detail']['affected_shift_ids']) == {first['id'], second['id']}
    assert alternate == second['participants'][0]['person_id']

    empty = copy.deepcopy(data)
    next(row for row in empty['shifts'] if row['id'] == second['id'])['participants'] = []
    assert any(f['detail']['available'] == 0 for f in _lead_findings(empty))


@pytest.mark.parametrize(('first_start', 'first_end', 'second_start', 'second_end'), [
    ('2026-10-04T23:00:00+02:00', '2026-10-05T03:00:00+02:00',
     '2026-10-05T00:00:00+02:00', '2026-10-05T04:00:00+02:00'),
    ('2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00',
     '2026-10-04T10:00:00+02:00', '2026-10-04T14:00:00+02:00'),
])
def test_shared_minimum_splits_overnight_and_partial_leave_intervals(
        h, first_start, first_end, second_start, second_end):
    data, _, _, lead, _ = _snapshot(h, first_start=first_start, first_end=first_end,
                                    second_start=second_start, second_end=second_end)
    data['availability'][-1]['end'] = (aware(second_start) + timedelta(hours=1)).isoformat()
    gaps = _lead_findings(data)
    assert gaps
    assert gaps and all(row['detail']['available'] == 0 for row in gaps), gaps
    assert any(f['code'] == 'UNAVAILABLE' and f['person_id'] == lead
               for f in finding_observations(evaluate(data)))


def test_cp_sat_and_bounded_greedy_do_not_reinstate_leave_lead(h):
    data, *_ = _snapshot(h)
    solved = cp_sat_generate(copy.deepcopy(data), 10, workers=1, feasibility_only=True)
    assert solved['solver_status'] in {'INFEASIBLE', 'UNKNOWN', 'FEASIBLE', 'OPTIMAL'}
    assert not solved.get('translation_error')
    greedy = greedy_generate(copy.deepcopy(data), 10)
    observations = greedy.get('validation', {}).get('findings', [])
    assert any(f['code'] == 'LEAD_GAP' and f['detail']['available'] == 0 for f in observations)


def _overlap_override_snapshot(h, *, ordered=False):
    """Two concurrent duties plus a kept overlapping booking for the tier-1 lead."""
    lead, alternate, _ = h.seed['people']
    typ = h.configure('assignment_types', {'name': 'Concurrent overlap override duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2}], 'allow_shared_services': True,
                       'shared_duty_reason': 'Synthetic concurrent overlap override'}})['record']
    workspace = fast_workspace(h)
    workspace = fast_shift(h, workspace, start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00',
                           typ=typ['id'], people=[lead])['workspace']
    workspace = fast_shift(h, workspace, start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00',
                           typ=typ['id'], people=[alternate] if ordered else [])['workspace']
    workspace = fast_shift(h, workspace, start='2026-10-04T09:00:00+02:00', end='2026-10-04T13:00:00+02:00',
                           typ=typ['id'], people=[lead], location=1)['workspace']
    people = [lead] if ordered else [lead, alternate]
    requirement = (ordered_line(typ['id'], [lead], [alternate], continuity='continuous', maximum=2,
                                 count_scope='concurrent_duties') if ordered else
                   line(typ['id'], people, minimum=1, maximum=2, continuity='continuous'))
    if not ordered:
        requirement['settings']['team_lead_requirement']['count_scope'] = 'concurrent_duties'
    activate(h, proposal(h, [requirement]))
    data = h.snapshot(workspace)
    lead_shifts = [shift for shift in data['shifts']
                   if any(p['person_id'] == lead for p in shift['participants'])]
    empty = (next(shift for shift in data['shifts']
                   if any(p['person_id'] == alternate for p in shift['participants']))
             if ordered else next(shift for shift in data['shifts'] if not shift['participants']))
    for shift in lead_shifts:
        participant = shift['participants'][0]
        participant.update(team_lead=True, fixed=True, override_reason='Synthetic approved leave cover')
    data['availability'].append({'id': 'synthetic-overlap-leave', 'person_id': lead,
                                 'kind': 'approved_leave', 'start': '2026-10-04T08:00:00+02:00',
                                 'end': '2026-10-04T12:00:00+02:00'})
    if ordered:
        # Tier 2 is already named and available on the concurrent editable duty.
        empty['participants'][0].update(team_lead=True, fixed=True)
    return data, lead_shifts[0], empty, lead, alternate


def test_cp_sat_forwards_kept_overlap_for_leave_override_shared_lead(h):
    data, first, empty, lead, alternate = _overlap_override_snapshot(h)
    findings = _lead_findings(data)
    assert findings and findings[0]['detail']['available'] == 0
    assert any(f['code'] == 'TIME_OVERLAP' and f['person_id'] == lead
               for f in finding_observations(evaluate(data)))
    result = cp_sat_generate(copy.deepcopy(data), 10, workers=1, feasibility_only=True)
    assert result['status'] != 'translation_error', result
    assert result['solver_status'] in {'INFEASIBLE', 'FEASIBLE', 'OPTIMAL'}, result
    assert not result.get('translation_error'), result
    assert first['participants'][0]['team_lead'] is True


def test_cp_sat_partial_leave_keeps_promotable_lead_available_on_other_interval(h):
    lead, alternate, _ = h.seed['people']
    typ = h.configure('assignment_types', {'name': 'Partial interval lead duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2}], 'allow_shared_services': True,
                       'shared_duty_reason': 'Synthetic partial interval lead'}})['record']
    workspace = fast_workspace(h)
    workspace = fast_shift(h, workspace, start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00',
                           typ=typ['id'], people=[lead])['workspace']
    workspace = fast_shift(h, workspace, start='2026-10-04T08:00:00+02:00', end='2026-10-04T10:00:00+02:00',
                           typ=typ['id'], people=[])['workspace']
    workspace = fast_shift(h, workspace, start='2026-10-04T10:00:00+02:00', end='2026-10-04T12:00:00+02:00',
                           typ=typ['id'], people=[])['workspace']
    requirement = line(typ['id'], [lead, alternate], minimum=1, maximum=2, continuity='continuous')
    requirement['settings']['team_lead_requirement']['count_scope'] = 'concurrent_duties'
    activate(h, proposal(h, [requirement]))
    data = h.snapshot(workspace)
    data['availability'].append({'id': 'synthetic-partial-leave', 'person_id': lead,
                                 'kind': 'approved_leave', 'start': '2026-10-04T08:00:00+02:00',
                                 'end': '2026-10-04T10:00:00+02:00'})
    data['availability'].append({'id': 'synthetic-alternate-late-leave', 'person_id': alternate,
                                 'kind': 'approved_leave', 'start': '2026-10-04T10:00:00+02:00',
                                 'end': '2026-10-04T12:00:00+02:00'})
    result = cp_sat_generate(copy.deepcopy(data), 10, workers=1, feasibility_only=True)
    assert result['status'] != 'requirements_conflict', result
    assert result['solver_status'] in {'FEASIBLE', 'OPTIMAL'}, result
    assert not result.get('translation_error'), result
    assert any(row['participant']['person_id'] == alternate
               for row in result.get('additions', []))


def test_selection_order_skips_overlapped_leave_tier_without_false_lead_gap(h):
    data, _, empty, _, alternate = _overlap_override_snapshot(h, ordered=True)
    findings = _lead_findings(data)
    assert not findings
    result = cp_sat_generate(copy.deepcopy(data), 10, workers=1, feasibility_only=True)
    assert result['status'] != 'translation_error', result
    assert result['solver_status'] in {'INFEASIBLE', 'FEASIBLE', 'OPTIMAL'}, result
    assert not result.get('translation_error'), result


def test_whole_duty_selection_order_keeps_eligible_prospective_candidate(h):
    data, first, _, _, alternate = _overlap_override_snapshot(h, ordered=True)
    requirement = next(r for r in leadership.requirements(data, first, first['start'], first['end'])
                       if r.get('selection_order'))
    requirement = {**requirement, 'continuity': 'whole_duty'}
    groups = leadership._candidate_groups(data, first, requirement, {alternate},
                                          aware(first['start']), aware(first['end']))
    assert groups and alternate in groups[1]


def test_two_sided_overlap_override_excludes_both_lead_bookings(h, monkeypatch):
    data, _, _, lead, _ = _overlap_override_snapshot(h)
    lead_shifts = [shift for shift in data['shifts']
                   if any(p['person_id'] == lead for p in shift['participants'])]
    assert len(lead_shifts) == 2
    # Keep both protected lead bookings on the same shared-minimum interval.
    anchor_start, anchor_end = lead_shifts[0]['start'], lead_shifts[0]['end']
    lead_shifts[1]['start'], lead_shifts[1]['end'] = anchor_start, anchor_end
    lead_shifts[1]['participants'][0]['start'], lead_shifts[1]['participants'][0]['end'] = anchor_start, anchor_end
    findings = _lead_findings(data)
    assert findings and all(f['detail']['available'] == 0 for f in findings)
    for shift in lead_shifts:
        counted = leadership.counts(data, shift, shift['start'], shift['end'])
        assert counted['_groups'] and all(group['available'] == 0 for group in counted['_groups'])

    seen_overlap_sets = []
    from packages.domain import validation
    original_rule_coverage_people = validation.rule_coverage_people

    def record_overlap_set(*args, **kwargs):
        seen_overlap_sets.append(kwargs.get('overlap_pairs'))
        return original_rule_coverage_people(*args, **kwargs)

    monkeypatch.setattr(validation, 'rule_coverage_people', record_overlap_set)
    decisions = leadership.lead_decision_rationale(data, shifts=lead_shifts)
    assert decisions
    assert any((shift['id'], lead) in overlap_pairs for overlap_pairs in seen_overlap_sets
               for shift in lead_shifts)
    assert all((shift['id'], lead) in overlap_pairs for overlap_pairs in seen_overlap_sets
               if overlap_pairs is not None for shift in lead_shifts)

    result = cp_sat_generate(copy.deepcopy(data), 10, workers=1, feasibility_only=True)
    assert result['status'] != 'translation_error', result
    lead_evidence = [row for row in result.get('candidate_evidence', [])
                     if row['person_id'] == lead and row['shift_id'] in {shift['id'] for shift in lead_shifts}]
    assert len(lead_evidence) == 2
    assert all(not row['eligible_and_available'] for row in lead_evidence)
