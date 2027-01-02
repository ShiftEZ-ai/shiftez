"""Away rotations keep their original evidence and read each needed boundary once per evaluation."""
import copy
from datetime import timedelta

import pytest

from packages.domain import validation
from packages.domain.conditions import EvaluationSnapshot
from packages.domain.time import aware
from tests.test_fix_list_open_place_limits import _policy, _snapshot, _uid, _weekends_policy
from tests.test_validation_evaluate_parity import assert_same_as_reference


def test_away_dates_are_read_once_and_only_when_needed(monkeypatch):
    zone = 'Europe/London'
    row = {'person_id': 'p', 'department_available': False, 'starts_on': '2026-10-25', 'ends_on': '2026-10-26'}
    data = {'organisation': {'timezone': zone}, 'rotations': [
        row, dict(row, person_id='other'), dict(row, active=False), dict(row, department_available=True),
    ]}
    snapshot = EvaluationSnapshot({**data, '_person_rows': validation.index_person_rows(data)})
    calls, midnight = [], validation._midnight

    def counted(day, zone):
        calls.append((day, zone))
        return midnight(day, zone)

    monkeypatch.setattr(validation, '_midnight', counted)
    start = aware('2026-10-24T23:00Z')
    hour = timedelta(hours=1)
    assert not validation.rotation_blocks(snapshot, 'absent', start, start + hour)
    assert not calls
    assert not validation.rotation_blocks(snapshot, 'p', start - hour, start)
    assert calls == [(row['starts_on'], zone)]
    for i in range(26):  # Both 01:00 hours belong to this 25-hour day.
        a = start + i * hour
        assert validation.available_for_coverage(snapshot, 'p', a, a + hour) is (i == 25)
    assert calls == [(row['starts_on'], zone), (row['ends_on'], zone)]


def test_invalid_end_still_fails_only_after_the_start_is_reached():
    data = {'organisation': {'timezone': 'UTC'}, 'rotations': [
        {'person_id': 'p', 'department_available': False, 'starts_on': '2026-03-08', 'ends_on': 'invalid'},
    ]}
    start = aware('2026-03-08T00:00Z')
    for facts in (data, EvaluationSnapshot(data)):
        assert not validation.rotation_blocks(facts, 'p', start - timedelta(hours=1), start)
        with pytest.raises(ValueError, match='invalid'):
            validation.rotation_blocks(facts, 'p', start, start + timedelta(hours=1))


def test_away_rows_retain_order_identity_and_open_ends_across_spring_transition():
    row = {'person_id': 'p', 'department_available': False}
    rows = [dict(row, starts_on='2026-03-09'), dict(row, ends_on='2026-03-09'),
            dict(row, starts_on='2026-03-08', ends_on='2026-03-09'), dict(row, active=False),
            dict(row, department_available=True), dict(row)]
    data = {'organisation': {'timezone': 'America/New_York'}, 'rotations': rows}
    before = copy.deepcopy(data)
    snapshot = EvaluationSnapshot(data)
    start, end = aware('2026-03-08T05:00Z'), aware('2026-03-09T04:00Z')
    hour = timedelta(hours=1)
    for a, b, indices in [(end, end + hour, [0, 5]), (start, end, [1, 2, 5]),
                          (start - hour, start, [1, 5]), (start, end + hour, [0, 1, 2, 5])]:
        actual = validation.rotation_block_rows(snapshot, 'p', a, b)
        assert actual == validation.rotation_block_rows(data, 'p', a, b)
        assert all(r is rows[i] for r, i in zip(actual, indices, strict=True))
    assert data == before
    rows[0]['starts_on'] = '2026-03-08'
    assert validation.rotation_block_rows(data, 'p', start, end)[0] is rows[0]


def test_changed_rotation_rechecks_pooled_peers_and_mandatory_limit_explanations(monkeypatch):
    person, other = _uid('person-0'), _uid('person-1')
    peer, target = sorted((_uid('peer'), _uid('target')))
    cover = _policy('Shared cover', {'kind': 'minimum_cover', 'aggregation': 'service_group', 'minimum': 1},
                    scope={'service_ids': [_uid('service-sat-clinic')]})
    data = _snapshot(('Trainee', 'Colleague'), policies=[_weekends_policy(), cover], shifts=[
        {'id': sid, 'start': f'2026-10-{day}T08:00:00+02:00', 'end': f'2026-10-{day}T12:00:00+02:00',
         'people': assigned} for sid, day, assigned in [
             (_uid('existing'), '03', [other]), (peer, '17', []), (target, '17', [person])]])
    rotation = {'id': _uid('away'), 'person_id': person, 'department_available': False,
                'department_id': data['department']['id'], 'starts_on': '2026-10-01', 'cohort_id': _uid('cohort')}
    data['rotations'] = [rotation]
    for end, blocked in [('2026-10-17', False), ('2026-10-18', True), ('2026-10-17', False)]:
        rotation['ends_on'] = end
        findings = assert_same_as_reference(data, monkeypatch)['findings']
        assert any(f['code'] == 'EXTERNAL_ROTATION' and f['shift_id'] == target for f in findings) is blocked
        gaps = [f for f in findings if f['code'] == 'SCOPED_COVERAGE_GAP' and f['shift_id'] == peer]
        assert bool(gaps) is blocked
        if blocked:
            [gap] = gaps
            assert target in gap['detail']['affected_shift_ids']
            assert gap['cause']['limit_blocks']['limits'] == [
                {'name': 'Weekends', 'rule_id': _uid('policy-Weekends'), 'personal': False, 'count': 1}]
