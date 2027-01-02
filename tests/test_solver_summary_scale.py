"""Bound repeated work in solver explanations while preserving the full reasons."""
from collections import Counter
from copy import deepcopy
from datetime import date, timedelta

import pytest

from packages.domain import fill_priority
from packages.domain.candidate_evidence import candidate_evidence
from packages.domain.solver_summary import summarise
from packages.domain.validation import evaluate, finding_observations, prepare_assignment_trials
from tests.test_hotfix_placement_seniority import _four_tier_cross_location_world, _id
from tests.test_solver_rationale_truth import _crowd, _seat


def test_broad_exclusions_use_only_observed_editable_duties_and_keep_local_reasons():
    data = _crowd(8)
    people = list(data['people'])
    a, b, locked, filled = data['focus_ids']
    for shift in data['shifts']:
        shift['type_snapshot']['definition']['requirements'][0]['minimum'] = 1
    data['shifts'][2]['locked'] = True
    data['shifts'][3]['participants'] = [_seat(data['shifts'][3], people[-1])]
    inactive, missing, away = 'PERSON_INACTIVE', 'MEMBERSHIP_MISSING', 'UNAVAILABLE'

    def row(sid, person, *codes):
        return {'shift_id': sid, 'person_id': people[person],
                'exclusions': [{'code': code, 'reason': 'PRIVATE-DETAIL'} for code in codes]}

    # Person 0 retains both codes, 1 starts empty, 2 and 3 retain one each.
    # A filled duty clears 4's exclusion. Person 5's two codes never coincide.
    evidence = [
        row(locked, 0), row(b, 1), row(b, 0, missing, inactive), row(a, 2, inactive, missing),
        row(b, 4, missing), row(a, 0, inactive, missing, missing), row(b, 2, inactive),
        row(b, 3, away, missing), row(a, 1, missing), row(a, 3, missing, away), row(filled, 4),
        row(a, 5, inactive), row(b, 5, missing), row(a, 6, away), row(a, 7, away, inactive),
        row(filled, 6, missing), row(locked, 6, 'RESTRICTION'),
    ]
    validation = evaluate(data)
    editable = {a, b, filled}
    before = deepcopy((data, validation, evidence, editable))
    summary = summarise(data, validation, evidence, editable, trial_limit=0)
    assert summary['excluded_people'] == [
        {'code': missing, 'people_count': 2, 'message': '2 people excluded: no department membership'},
        {'code': inactive, 'people_count': 3, 'message': '3 people excluded: marked inactive'},
    ]
    earlier, later = sorted(people[6:8])
    assert [(r['code'], r['person_id'], r['session_count']) for r in summary['top_reasons']] == [
        (missing, None, 2), (away, people[3], 2), (inactive, None, 1),
        (away, earlier, 1), (away, later, 1)]
    first, second, fixed = summary['open_places']
    assert [r['shift_id'] for r in (first, second, fixed)] == [a, b, locked]
    assert [[p['person_id'] for p in r['people']] for r in (first, second, fixed)] == [
        [people[6], people[7]], [people[3]], []]
    assert [(r['code'], r['people']) for r in first['exclusion_counts']] == [
        (inactive, 4), (missing, 4), (away, 3)]
    assert 'PRIVATE-DETAIL' not in str(summary)
    # Noneditable open sessions still need their own ordered explanations.
    scoped = summarise(data, validation, evidence, {a, filled}, trial_limit=0)
    assert [(r['code'], r['people_count']) for r in scoped['excluded_people']] == [(missing, 4), (inactive, 4)]
    assert scoped['open_places'][1]['exclusion_counts'] == second['exclusion_counts']
    assert scoped['open_places'][1]['people'] == second['people']
    assert (data, validation, evidence, editable) == before


def test_empty_intersections_stop_scanning_but_keep_both_evidence_passes_cancellable():
    data = _crowd(3)
    shift = data['shifts'][0]
    pid, second, assigned = data['people']
    shift['participants'] = [_seat(shift, assigned)]
    sid = shift['id']
    validation = evaluate(data)
    scans = 0
    position = None
    checkpoints = []

    class Exclusions(list):
        def __iter__(self):
            nonlocal scans
            scans += 1
            return super().__iter__()

    class Evidence(list):
        def __iter__(self):
            nonlocal position
            for index, row in enumerate(super().__iter__()):
                position = index
                yield row
            position = None

    def check():
        if position is not None:
            checkpoints.append(position)

    # Filled duties have no local explanation scans. One person starts empty,
    # the other loses their last common code on their second observation.
    empty = {'shift_id': sid, 'person_id': pid, 'exclusions': Exclusions()}
    inactive = {**empty, 'exclusions': Exclusions([{'code': 'PERSON_INACTIVE'}])}
    missing = {**empty, 'person_id': second, 'exclusions': Exclusions([{'code': 'MEMBERSHIP_MISSING'}])}
    rows = Evidence([missing, empty, {**inactive, 'person_id': second}] + [inactive, missing] * 2047)
    expected = summarise(data, validation, [], {sid}, trial_limit=0)
    result = summarise({**data, '_check_budget': check}, validation, rows, {sid}, trial_limit=0)
    assert result == expected
    assert checkpoints == [0, 2048, 4096] * 2
    assert scans == 3

    def cancel():
        check()
        if len(checkpoints) == stop:
            raise TimeoutError

    trace = checkpoints.copy()
    for stop in range(1, len(trace) + 1):
        position = None
        checkpoints.clear()
        with pytest.raises(TimeoutError):
            summarise({**data, '_check_budget': cancel}, validation, rows, {sid}, trial_limit=0)
        assert checkpoints == trace[:stop]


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
