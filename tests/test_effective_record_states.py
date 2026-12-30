from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

from apps.api.services.planning_context import exclusion
from packages.domain.validation import (effective_record_state,
                                        prepare_assignment_trials,
                                        qualification_evidence_state,
                                        qualification_record_state,
                                        record_completeness_issues)


WINDOW_START = datetime(2026, 10, 1, tzinfo=UTC)
WINDOW_END = datetime(2026, 10, 8, tzinfo=UTC)


def classify(rows):
    return effective_record_state(rows, WINDOW_START, WINDOW_END, zone='UTC')


def test_effective_record_state_distinguishes_all_states_and_keeps_rows_unchanged():
    rows = [{'id': 'current', 'starts_on': '2026-01-01', 'ends_on': None},
            {'id': 'future', 'starts_on': '2026-10-04', 'ends_on': None},
            {'id': 'historical', 'starts_on': '2025-01-01', 'ends_on': '2026-09-30'},
            {'id': 'inactive', 'starts_on': '2026-01-01', 'ends_on': None, 'revoked': True}]
    before = deepcopy(rows)
    assert classify([rows[0]])['state'] == 'current'
    assert classify([{'id': 'day-one', 'starts_on': '2026-10-01', 'ends_on': None}])['state'] == 'current'
    assert classify([rows[1]])['state'] == 'future'
    assert classify([{'id': 'later', 'starts_on': '2027-01-01', 'ends_on': None}])['state'] == 'future'
    assert classify([rows[2]])['state'] == 'historical'
    assert classify([rows[3]])['state'] == 'inactive'
    assert classify([]) == {'state': 'missing', 'reason': 'no_effective_record', 'interval': None, 'record_ids': []}
    assert rows == before


def test_partial_window_is_explicit_and_never_a_current_missing_gap():
    result = classify([{'id': 'partial', 'starts_on': '2026-01-01', 'ends_on': '2026-10-04'}])
    assert result['state'] == 'historical'
    assert result['reason'] == 'ends_during_planning_window'
    assert result['interval'] == {
        'starts_at': '2026-01-01T00:00:00+00:00',
        'ends_at': '2026-10-04T00:00:00+00:00',
    }
    day_one_partial = classify([{'id': 'day-one-partial', 'starts_on': '2026-10-01', 'ends_on': '2026-10-04'}])
    assert day_one_partial['state'] == 'historical'
    assert day_one_partial['reason'] == 'ends_during_planning_window'
    assert day_one_partial['interval'] == {
        'starts_at': '2026-10-01T00:00:00+00:00',
        'ends_at': '2026-10-04T00:00:00+00:00',
    }


def test_qualification_record_state_filters_effective_records_and_ignores_other_exclusions():
    data = {
        'organisation': {'timezone': 'UTC'},
        'workspace': {'starts_on': '2026-10-01', 'ends_on': '2026-10-08'},
        'people': {'p1': {'id': 'p1', 'active': True}},
        'types': {'t1': {'department_id': 'd1'}},
        'memberships': [], 'eligibilities': [],
        'grants': [
            {'id': 'wrong-capability', 'person_id': 'p1', 'capability_id': 'other',
             'department_id': 'd1', 'service_id': 's1', 'starts_on': '2020-01-01', 'ends_on': None},
            {'id': 'wrong-dept', 'person_id': 'p1', 'capability_id': 'required',
             'department_id': 'd2', 'service_id': 's1', 'starts_on': '2020-01-01', 'ends_on': None},
            {'id': 'wrong-service', 'person_id': 'p1', 'capability_id': 'required',
             'department_id': 'd1', 'service_id': 's2', 'starts_on': '2020-01-01', 'ends_on': None},
            {'id': 'matching-future', 'person_id': 'p1', 'capability_id': 'scoped',
             'department_id': 'd1', 'service_id': 's1', 'starts_on': '2026-10-04', 'ends_on': None},
        ],
        'programme_memberships': [
            {'id': 'wrong-department', 'person_id': 'p1', 'programme_id': 'prog1',
             'department_id': 'd2', 'starts_on': '2020-01-01', 'ends_on': None},
            {'id': 'matching-historical', 'person_id': 'p1', 'programme_id': 'prog2',
             'department_id': 'd1', 'starts_on': '2025-01-01', 'ends_on': '2026-09-30'},
        ],
    }
    shift = {'id': 'sh1', 'start': '2026-10-02T08:00:00Z', 'end': '2026-10-02T12:00:00Z',
             'assignment_type_id': 't1', 'service_ids': ['s1']}
    assert qualification_record_state(data, 'p1', shift, {
        'code': 'CAPABILITY_NOT_GRANTED', 'capability_id': 'required'})['state'] == 'missing'
    assert qualification_record_state(data, 'p1', shift, {
        'code': 'CAPABILITY_NOT_GRANTED', 'capability_id': 'scoped'})['state'] == 'future'
    assert qualification_record_state(data, 'p1', shift, {
        'code': 'CAPABILITY_NOT_GRANTED', 'capability_id': 'scoped', 'service_id': 's2'})['state'] == 'missing'
    assert qualification_record_state(data, 'p1', shift, {
        'code': 'PROGRAMME_MISSING', 'department_id': 'd1', 'programme_ids': ['prog1']})['state'] == 'missing'
    assert qualification_record_state(data, 'p1', shift, {
        'code': 'PROGRAMME_MISSING', 'department_id': 'd1', 'programme_ids': ['prog2']})['state'] == 'historical'
    assert qualification_record_state(data, 'absent', shift, {'code': 'PERSON_INACTIVE'})['state'] == 'missing'
    for code in ('UNAVAILABLE', 'RESTRICTION', 'EXTERNAL_ROTATION', 'OVERTIME_NOT_ALLOWED'):
        assert qualification_record_state(data, 'p1', shift, {'code': code}) is None

    source = prepare_assignment_trials({
        **data, 'availability': [], 'rotations': [], 'mentorships': [], 'shifts': [], 'policies': [],
    })
    actor = SimpleNamespace(department_id='d1', permits=lambda *_roles: True)
    for code in ('UNAVAILABLE', 'RESTRICTION', 'EXTERNAL_ROTATION', 'OVERTIME_NOT_ALLOWED'):
        row = exclusion(source, actor, shift, 'p1', {'code': code})
        assert 'effective_state' not in row and 'effective_reason' not in row and 'effective_interval' not in row
    scoped_row = exclusion(source, actor, shift, 'p1', {'code': 'CAPABILITY_NOT_GRANTED', 'capability_id': 'scoped'})
    assert scoped_row['effective_state'] == 'future'


def test_disabled_record_wins_over_its_effective_dates():
    result = classify([{'id': 'disabled', 'starts_on': '2026-01-01', 'ends_on': None, 'active': False}])
    assert result['state'] == 'inactive'
    assert result['reason'] == 'record_inactive'


def test_qualification_record_state_uses_workspace_window_for_membership_eligibility_and_person():
    data = {
        'organisation': {'timezone': 'UTC'},
        'workspace': {'starts_on': '2026-10-01', 'ends_on': '2026-10-08'},
        'people': {'p1': {'id': 'p1', 'active': True}, 'p2': {'id': 'p2', 'active': False}},
        'memberships': [{'id': 'm1', 'person_id': 'p1', 'department_id': 'd1',
                         'starts_on': '2026-01-01', 'ends_on': '2026-09-30'}],
        'eligibilities': [{'id': 'e1', 'person_id': 'p1', 'service_id': 's1',
                           'starts_on': '2026-10-04', 'ends_on': None}],
        'programme_memberships': [], 'grants': [],
        'types': {'t1': {'department_id': 'd1'}},
    }
    shift = {'start': '2026-10-02T08:00:00Z', 'end': '2026-10-02T12:00:00Z',
             'assignment_type_id': 't1', 'service_ids': ['s1']}
    assert qualification_record_state(data, 'p1', shift, {
        'code': 'MEMBERSHIP_MISSING', 'department_id': 'd1'})['state'] == 'historical'
    assert qualification_record_state(data, 'p1', shift, {
        'code': 'ELIGIBILITY_MISSING', 'service_id': 's1'})['state'] == 'future'
    assert qualification_record_state(data, 'p2', shift, {'code': 'PERSON_INACTIVE'})['state'] == 'inactive'


def test_qualification_evidence_and_completeness_edge_cases():
    data = {
        'organisation': {'timezone': 'UTC'},
        'workspace': {'department_id': 'd1', 'starts_on': '2026-10-01', 'ends_on': '2026-10-08'},
        'people': {
            'p1': {'id': 'p1', 'active': True},
            'p2': {'id': 'p2', 'active': True},
            'p3': {'id': 'p3', 'active': False, 'inactive_from': '2026-10-03'},
        },
        'memberships': [
            # Intentionally omit `id` to ensure evidence state does not rely on record_ids.
            {'person_id': 'p1', 'department_id': 'd1', 'starts_on': '2025-01-01', 'ends_on': '2026-09-20'},
            {'person_id': 'p2', 'department_id': 'd1', 'starts_on': '2025-01-01', 'ends_on': '2026-09-30'},
            {'person_id': 'p3', 'department_id': 'd1', 'starts_on': '2025-01-01', 'ends_on': None},
        ],
        'eligibilities': [], 'programme_memberships': [], 'grants': [],
        'availability': [], 'rotations': [], 'mentorships': [],
        'categories': {}, 'programmes': {}, 'types': {'t1': {'department_id': 'd1'}}, 'shifts': [],
    }
    shift = {'start': '2026-10-02T08:00:00Z', 'end': '2026-10-02T12:00:00Z',
             'assignment_type_id': 't1', 'service_ids': []}
    assert qualification_evidence_state(data, 'p1', shift, {
        'code': 'MEMBERSHIP_MISSING', 'department_id': 'd1'}) == 'confirmed_ineligible'

    # Empty shifts still emit effective_state_counts, and differing intervals do not claim one effective_interval.
    issues = {row['code']: row for row in record_completeness_issues(data, [])}
    assert issues['PERSON_INACTIVE']['effective_state'] == 'inactive'
    assert issues['PERSON_INACTIVE']['effective_state_counts'] == {'inactive': 1}
    assert issues['PERSON_INACTIVE']['effective_interval'] == {
        'starts_at': None, 'ends_at': '2026-10-03T00:00:00+00:00',
    }
    assert issues['MEMBERSHIP_MISSING']['effective_state'] == 'historical'
    assert issues['MEMBERSHIP_MISSING']['effective_reason'] == 'ended_before_planning_window'
    assert issues['MEMBERSHIP_MISSING']['effective_state_counts'] == {'historical': 2}
    assert 'effective_interval' not in issues['MEMBERSHIP_MISSING']
