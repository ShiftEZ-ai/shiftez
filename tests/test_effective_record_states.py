from copy import deepcopy
from datetime import datetime, timezone

from packages.domain.validation import effective_record_state, qualification_record_state


WINDOW_START = datetime(2026, 10, 1, tzinfo=timezone.utc)
WINDOW_END = datetime(2026, 10, 8, tzinfo=timezone.utc)


def classify(rows):
    return effective_record_state(rows, WINDOW_START, WINDOW_END, zone='UTC')


def test_effective_record_state_distinguishes_all_states_and_keeps_rows_unchanged():
    rows = [{'id': 'current', 'starts_on': '2026-01-01', 'ends_on': None},
            {'id': 'future', 'starts_on': '2026-10-04', 'ends_on': None},
            {'id': 'historical', 'starts_on': '2025-01-01', 'ends_on': '2026-09-30'},
            {'id': 'inactive', 'starts_on': '2026-01-01', 'ends_on': None, 'revoked': True}]
    before = deepcopy(rows)
    assert classify([rows[0]])['state'] == 'current'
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
