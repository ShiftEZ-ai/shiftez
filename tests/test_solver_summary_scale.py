"""Person-specific explanations must not rebuild the draft's allocation groups."""
from collections import Counter
from copy import deepcopy
from datetime import date, timedelta

import pytest

from packages.domain import fill_priority
from packages.domain.candidate_evidence import candidate_evidence
from packages.domain.solver_summary import summarise
from packages.domain.validation import evaluate, finding_observations, prepare_assignment_trials
from tests.test_hotfix_placement_seniority import _four_tier_cross_location_world, _id
from tests.test_solver_rationale_truth import _seat


def _month():
    days = 31
    source = _four_tier_cross_location_world(max_duties=7, people=[
        {'id': _id(f'res-{i}'), 'name': f'Resident {i}'} for i in range(16)])
    first = date(2027, 1, 4)
    source['workspace']['ends_on'] = (first + timedelta(days=days)).isoformat()
    people = sorted(source['people'])
    shifts = []
    for day in range(days):
        on = first + timedelta(days=day)
        for i in range(20):
            template = source['shifts'][min(i // 6, 3)]
            shift = {**template, 'id': _id(f'session-{day}-{i}'),
                     'start': f'{on}T08:00:00+00:00', 'end': f'{on}T12:00:00+00:00'}
            if i >= len(people):
                shift.update(start=f"{on}T13:00:00+00:00", end=f"{on}T17:00:00+00:00")
            if i < len(people):
                shift['participants'] = [_seat(shift, people[i])]
            shifts.append(shift)
    source.update(fingerprint="synthetic-month", shifts=shifts, focus_ids=[s['id'] for s in shifts])
    return source


def test_month_of_priority_explanations_keeps_personal_caps_without_rebuilding_order(monkeypatch):
    source = _month()
    original = deepcopy(source)
    data = prepare_assignment_trials(source)
    validation = evaluate(data)
    assert validation['valid']
    evidence = [candidate_evidence(data, pid, shift) for shift in data['shifts'] for pid in data['people']]

    def unexpected(*args, **kwargs):
        pytest.fail("Summary rebuilt global allocation order for a personal placement trial")

    monkeypatch.setattr(fill_priority, 'mandatory_order_groups', unexpected)
    summary = summarise(data, validation, evidence, set(data['focus_ids']))
    skipped = summary['skipped_priority_services']
    assert len(skipped) == 62
    assert {row['shift_id'] for row in skipped} == {_id(f'session-{day}-{i}') for day in range(31) for i in (16, 17)}
    # The first four complete weeks hit seven duties. Three days in the final week leave capacity.
    reasons = Counter(tuple(reason['code'] for reason in person['reasons'])
                      for row in skipped for person in row['candidates'])
    assert reasons == {('MAX_DUTIES',): 28 * 2 * 16, ('NO_BLOCKER_FOUND',): 3 * 2 * 16}
    assert original == source


def test_personal_explanation_matches_full_check_but_never_certifies_a_draft():
    data = _four_tier_cross_location_world(max_duties=1)
    pid = _id('res-1')
    for shift in data['shifts'][2:]:
        shift['participants'] = [_seat(shift, pid)]
    trial = {**data, 'quota_subjects': {pid}, 'person_rule_subjects': {pid}, 'skip_coverage': True}
    full = evaluate(trial, explain_findings=False, _skip_rounds=True)
    personal = evaluate(trial, explain_findings=False, _skip_rounds=True, _person_blockers_only=True)
    assert not full['valid'] and 'valid' not in personal
    assert any(row['code'] == 'ALLOCATION_ORDER' for row in finding_observations(full))

    def blockers(result):
        return [row for row in finding_observations(result) if row['person_id'] == pid and row['severity'] == 'error']

    assert blockers(personal) == blockers(full)
    assert {row['code'] for row in blockers(personal)} == {'MAX_DUTIES'}
