"""Personal workload limits keep their canonical windows and decision context."""
from datetime import date, timedelta

import pytest

from apps.api.services import person_workload
from packages.domain.time import overlaps
from tests.rota_strategies import instant, policy, snapshot, uid
from tests.test_changes_inside_a_duty import world
from tests.test_replaced_limits import DUTIES, all_of, one_of, rota, written

FIRST = date(2027, 6, 14)
HOURS = {'kind': 'max_hours', 'window': 'day', 'hours': 12}


def test_only_hour_limits_narrow_the_candidates_for_each_day(monkeypatch):
    policies = [policy('hours', HOURS), policy('duties', {
        'kind': 'max_duties', 'window': 'day', 'maximum': 2, 'group_by': 'weekday'})]
    data = rota([(day, 'day', 'own') for day in reversed(range(28))], policies)
    original = person_workload.counted_in
    candidates = {'max_hours': [], 'max_duties': []}

    def count(rule, decide, rows, start, end):
        candidates[rule['kind']].append(len(rows))
        return original(rule, decide, rows, start, end)

    monkeypatch.setattr(person_workload, 'counted_in', count)
    limits = person_workload._limits(data, uid('p0'), FIRST, FIRST + timedelta(days=28))
    assert [row['actual'] for row in limits if row['kind'] == 'max_hours'] == [8] * 28
    assert [(row['group'], row['actual']) for row in limits if row['kind'] == 'max_duties'] == [
        (day % 7, 1) for day in range(28)]
    assert candidates['max_duties'] == [28] * 28
    assert sum(candidates['max_hours']) == 28


def compared_limits(monkeypatch, data, first, days):
    """Compare candidates in selection order, then the complete result against a full scan."""
    select, count = person_workload.workload_selected, person_workload.counted_in
    selected = []

    def remember(*args):
        nonlocal selected
        selected, unknown = select(*args)
        return selected, unknown

    def full_scan(rule, decide, rows, start, end):
        assert rows == [row for row in selected if overlaps(start, end, row[2], row[3])]
        return count(rule, decide, selected, start, end)

    last = first + timedelta(days=days)
    actual = person_workload._limits(data, uid('p0'), first, last)
    with monkeypatch.context() as patch:
        patch.setattr(person_workload, 'workload_selected', remember)
        patch.setattr(person_workload, 'counted_in', full_scan)
        assert actual == person_workload._limits(data, uid('p0'), first, last)
    return actual


@pytest.mark.parametrize('zone, change, hours', [
    ('Europe/London', date(2027, 3, 28), 23), ('America/New_York', date(2027, 11, 7), 25)])
def test_nested_work_across_clock_change_and_empty_day(monkeypatch, zone, change, hours):
    first = change - timedelta(days=1)
    data = snapshot({'zone': zone, 'first': first.isoformat(), 'people': 1, 'leave': [], 'rules': [],
                     'cover': {'day': [0, None], 'night': [0, None]},
                     'duties': [[1, 'day'], [0, 'night'], [0, 'day']], 'placed': [[i, 0] for i in range(3)]})
    data['policies'] = [policy(window, {**HOURS, 'window': window}) for window in ('day', 'week', 'rolling')]
    # This commitment contains shorter duties and ends exactly on the next window boundary.
    data['availability'] = [{'id': uid('external'), 'kind': 'external_commitment', 'person_id': uid('p0'),
                             'start': instant(first, '07:00', zone).isoformat(),
                             'end': instant(change + timedelta(days=1), '00:00', zone).isoformat()}]
    rows = compared_limits(monkeypatch, data, first, 3)
    assert [row['actual'] for row in rows if row['policy_name'] == 'day'] == [17, hours, 0]
    assert {row['policy_name'] for row in rows} == {'day', 'week', 'rolling'}


@pytest.mark.parametrize('revoked', [False, True])
@pytest.mark.parametrize('maximum, counted', [(16, [8, 8, 0]), (48, [24, 16, 0])])
def test_clinic_replacement_and_dated_skill(monkeypatch, revoked, maximum, counted):
    policies = written({'kind': 'max_hours', 'window': 'week'}, 'hours', 40, maximum, DUTIES['a clinic'])
    policies.append(policy('skill', HOURS, all_of(one_of('capability_ids', uid('skill')))))
    data = world([(0, 'day', 'elsewhere', ('p0',)), (1, 'day', 'own', ('p0',)),
                  (2, 'day', 'elsewhere', ('p0',)), (7, 'day', 'own', ('p0',)),
                  (8, 'day', 'elsewhere', ('p0',))], policies, [('p0', 'skill', 1)])
    data['grants'][0].update(revoked=revoked, ends_on='2027-06-16')
    rows = compared_limits(monkeypatch, data, FIRST, 21)
    assert [(row['start'][:10], row['actual']) for row in rows if row['policy_name'] == 'skill'] == (
        [] if revoked else [('2027-06-15', 8)])
    assert [row['actual'] for row in rows if row['policy_name'] == 'general'] == [24, 16, 0]
    assert [row['actual'] for row in rows if row['policy_name'] == 'own'] == counted
