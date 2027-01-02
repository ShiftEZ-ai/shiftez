"""The indexed preview may cache dates only while picks change seats, not their dated inputs."""
from datetime import date
from random import Random

import pytest

from apps.api.services import staffing
from apps.api.services.issues import best_replacements
from packages.domain import conditions, fairness
from packages.domain.conditions import COVER_CATALOGUE_KEYS, COVER_DUTY_AUTHORITY_KEYS
from packages.domain.time import aware
from packages.domain.validation import PERSON_ROWS
from tests.scheduler_departments import department
from tests.test_replace_ranking import reference_replacements, staffed, with_person_rules


IMMUTABLE_DATED_SNAPSHOT_FIELDS = ('rotation_type_service_grants', *COVER_CATALOGUE_KEYS, *COVER_DUTY_AUTHORITY_KEYS)


class DatedInputs(dict):
    """Fail if date calculations start reading mutable seats or a candidate's filtered rule pool."""
    fields = {*PERSON_ROWS, 'organisation', 'workspace', *IMMUTABLE_DATED_SNAPSHOT_FIELDS}

    def __contains__(self, key):
        assert key in self.fields, f'Date cache depends on a reduced or mutable field: {key}'
        return super().__contains__(key)

    def __getitem__(self, key):
        assert key in self.fields, f'Date cache depends on a reduced or mutable field: {key}'
        return super().__getitem__(key)

    def get(self, key, default=None):
        if key == '_person_rows':  # Compare uncached calculations from the guarded complete rows.
            return None
        assert key in self.fields, f'Date cache depends on a reduced or mutable field: {key}'
        return super().get(key, default)


def test_preview_date_cache_reads_only_complete_immutable_dated_inputs(h, monkeypatch):
    data, _ = department(h, 91, people=12, days=4, rules='full', leave_rate=.1)
    data = with_person_rules(staffed(data, Random(9)), Random(10))
    targets = {(s['id'], p['person_id']): ['test'] for s in data['shifts'][:4] for p in s['participants']}
    expected = reference_replacements(data, targets, set(data['people']))
    original = staffing.evaluate
    checked = []
    baselines = []

    def check_complete(view, **kwargs):
        if 'person_rule_subjects' not in view:
            baselines.append(view.get('_staffing_baseline'))
            return original(view, **kwargs)
        for key in IMMUTABLE_DATED_SNAPSHOT_FIELDS:
            assert view.get(key) == data.get(key), key
        for pid in view['person_rule_subjects']:
            for name in PERSON_ROWS:
                assert [r for r in view.get(name, []) if r['person_id'] == pid] == [
                    r for r in data.get(name, []) if r['person_id'] == pid], (name, pid)
            static = DatedInputs(view)
            a, b = aware(data['shifts'][0]['start']), aware(data['shifts'][-1]['end'])
            assert conditions.change_points(view, pid, a, b) == [
                a, *(point for point in conditions._change_points(static, pid) if a < point < b)]
            first, last = date(2026, 10, 4), date(2026, 10, 8)
            assert fairness.member_days(view, pid, first, last) == fairness._member_days(static, pid, first, last)
            checked.append(pid)
        return original(view, **kwargs)

    monkeypatch.setattr(staffing, 'evaluate', check_complete)
    assert best_replacements(data, targets, set(data['people'])) == expected
    assert checked and baselines


def test_preview_date_cache_guard_covers_rotation_grant_duty_catalogues():
    snapshot = {
        'organisation': {'timezone': 'UTC'},
        'workspace': {'department_id': 'd1'},
        'memberships': [],
        'grants': [],
        'eligibilities': [],
        'availability': [],
        'mentorships': [],
        'programme_memberships': [{'person_id': 'p1', 'programme_id': 'pr1', 'starts_on': '2026-10-01'}],
        'rotations': [{'person_id': 'p1', 'cohort_id': 'c1', 'rotation_type_id': 'rt1', 'starts_on': '2026-10-01'}],
        'categories': {},
        'capabilities': {},
        'programmes': {'pr1': {'starts_on': '2026-10-01'}},
        'cohorts': {'c1': {'programme_id': 'pr1', 'starts_on': '2026-10-01'}},
        'rotation_types': {'rt1': {'starts_on': '2026-10-01'}},
        'rotation_type_service_grants': [{'rotation_type_id': 'rt1', 'service_id': 's1', 'department_id': 'd1'}],
        '_duty_programmes': {'pr1': {'starts_on': '2026-10-01', 'ends_on': '2026-10-05'}},
        '_duty_cohorts': {'c1': {'programme_id': 'pr1', 'starts_on': '2026-10-01', 'ends_on': '2026-10-06'}},
        '_duty_rotation_types': {'rt1': {'starts_on': '2026-10-01', 'ends_on': '2026-10-07'}},
        'shifts': [],
        'policies': [],
    }
    static = DatedInputs(snapshot)
    a, b = aware('2026-10-04T00:00:00+00:00'), aware('2026-10-09T00:00:00+00:00')
    points = [a, *(point for point in conditions._change_points(static, 'p1') if a < point < b)]
    assert points == [aware(ts) for ts in (
        '2026-10-04T00:00:00+00:00', '2026-10-05T00:00:00+00:00',
        '2026-10-06T00:00:00+00:00', '2026-10-07T00:00:00+00:00')]
    assert conditions.change_points({**snapshot, '_person_dates_cache': {}}, 'p1', a, b) == points
    with pytest.raises(AssertionError, match='reduced or mutable field: shifts'):
        _ = static['shifts']
    with pytest.raises(AssertionError, match='reduced or mutable field: policies'):
        _ = 'policies' in static


@pytest.mark.parametrize('change', ['missing', 'interval'])
def test_indexed_preview_refuses_a_seat_changed_outside_move_seat(h, change):
    data, _ = department(h, 92, people=6, days=2, rules='none', leave_rate=0)
    data = staffed(data, Random(3))
    shift = data['shifts'][0]
    seat = shift['participants'][0]
    index = staffing.people_index(data)
    if change == 'missing':
        index['duties'][seat['person_id']] = []
    else:
        seat['end'] = shift['start']
    before = dict(seat)
    with pytest.raises(AssertionError, match='indexed seat'):
        staffing.move_seat(index, shift, seat, h.seed['people'][1])
    assert seat == before
