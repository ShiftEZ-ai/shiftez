"""Snapshot acquisition needs whole quota windows and the longest duty-run witness."""
from copy import deepcopy
from datetime import date
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from apps.api import snapshots
from packages.domain import conditions, duty_runs, quotas
from tests.test_rule_lines import line, person, rule
from tests.test_rule_map_repeating_quotas import CHANGE, PERSON, REPEATS, VERSIONS, block, counting, limit, rota


def rest(days, hours, **fields):
    settings = {duty_runs.REST: {'run_days': days, 'assignment_type_ids': [PERSON]}}
    return counting(duty_runs.REST, 2, line(numbers={'min': {'value': hours}}, settings=settings), **fields)


def workspace(data):
    w = data['workspace']
    return SimpleNamespace(id=w['id'], starts_on=date.fromisoformat(w['starts_on']), ends_on=date.fromisoformat(w['ends_on']))


@pytest.mark.parametrize('padding', [True, False])
def test_snapshot_does_not_link_unrelated_dated_limits(monkeypatch, padding):
    weekly = rule('duties_per_week', limit(5), limit(4, who=person(PERSON), starts_on=CHANGE))
    data = rota(weekly, rest(31, 168)) if padding else rota(weekly)
    before = deepcopy(data)
    seen = []
    by_people = conditions._lines_by_people

    def record(lines):
        seen.extend(c['id'] for c, _, _ in lines if c['id'] == weekly['id'])
        return by_people(lines)

    monkeypatch.setattr(conditions, '_lines_by_people', record)
    conditions.active_rules(data)
    assert len(seen) >= 2
    seen.clear()
    if padding:
        assert duty_runs.context_padding(data) == 41
    else:
        trial = rule('duties_per_week', limit(6))
        result = snapshots.line_trial_snapshot(data, workspace(data), trial, 'Europe/London', data,
                                               planned_publication_intervals=[])
        assert result is not None and 'quota_context' not in result
    assert not seen
    assert data == before


def window(data, padding, policies):
    zone = 'Europe/London'
    return snapshots._quota_window(*snapshots.snapshot_window(workspace(data), zone, padding_days=padding), policies, zone)


def compare(data):
    before = deepcopy(data)
    reference = snapshots.DomainSnapshot(deepcopy(data))
    active = conditions.active_rules(reference)
    expected = quotas.applicable_policies(reference, active=active)
    rules = conditions.active_rules(reference, overrides=False, read_quality={})
    padding = max((r['run_days'] + duty_runs.rest_tail_days(r['hours']) for p in rules
                   if (r := p['definition']['rule'])['kind'] == duty_runs.REST), default=0)
    actual = snapshots.DomainSnapshot(data)
    days = duty_runs.context_padding(actual)
    assert actual.read_quality == {}
    found = quotas.applicable_policies(actual, snapshot_window=True)
    assert days == padding and found == expected
    assert window(actual, days, found) == window(reference, padding, expected)
    assert actual.read_quality == reference.read_quality
    assert actual == before
    return days, found, actual.read_quality


@pytest.mark.parametrize('entry,version', VERSIONS)
@pytest.mark.parametrize('repeat', REPEATS.values())
def test_whole_quota_read_keeps_personal_and_older_windows_in_order(entry, version, repeat):
    settings = block(starts_on='2026-01-01', ends_on=None, **repeat)
    earlier = counting(entry, version, limit(5, settings=settings),
                       limit(3, who=person(PERSON), settings=settings), ends_on=CHANGE)
    later = counting(entry, version, limit(4, settings=block(starts_on=CHANGE, ends_on=None, **repeat)),
                     starts_on=CHANGE, revision=2)
    data = rota(earlier, later, rest(2, 12))
    data['_older_rules'] = [(earlier['id'], 1, [])]
    _, found, _ = compare(data)
    assert {p['id'] for p in found} == {earlier['id'], later['id']}
    assert any(p.get('_older_version') for p in found)


def test_padding_keeps_every_live_rest_copy_and_quota_read_reports_incomplete_goal():
    goal = rule('fair_share', line(numbers={'apply': {'level': 'medium'}}))
    captured = rest(31, 168, _skip_safety_scope=True)
    today = rest(30, 96, id=captured['id'], revision=2, _current_safety_scope=True)
    data = rota(goal, captured, rest(1, 24), today, rule('duties_per_week', limit(3)))
    days, found, quality = compare(data)
    assert days == 30 + duty_runs.rest_tail_days(96)
    assert found == []
    assert [(f['code'], f['rule_id']) for f in quality['_fair_share_goal_findings']] == [
        ('FAIR_SHARE_GOAL_INCOMPLETE', goal['id'])]


def test_a_personal_fact_alone_can_supply_a_quota_and_widen_the_window():
    data = rota(rule('duties_per_week', limit(5)))
    own = limit(6, settings={'block_quota': {'starts_on': '2026-05-01', 'ends_on': '2026-12-01'}})
    data['scheduling_facts'] = [{'id': own['id'], 'department_id': 'd', 'person_id': PERSON,
                                 'kind': 'target', 'status': 'active', 'starts_on': '2026-05-01',
                                 'ends_on': '2026-12-01', 'data': {'catalogue_id': 'duties_per_month', 'line': own}}]
    days, found, _ = compare(data)
    assert [p['id'] for p in found] == [own['id']]
    assert window(data, days, found) != window(data, days, [])


@pytest.mark.parametrize('department', ['d', 'hidden'])
def test_malformed_safety_rule_still_refuses_before_window_selection(department):
    broken = counting('rest_between_duties', 1, line(numbers={'min': {'value': -4}}), department_id=department)
    data = rota(rest(1, 24), broken)
    before = deepcopy(data)
    for read in (conditions.active_rules, duty_runs.context_padding, lambda d: quotas.applicable_policies(d, snapshot_window=True)):
        with pytest.raises(ValidationError) as error:
            read(data)
        if department == 'hidden':
            assert error.value.errors()[0]['loc'] == ('rules', 'other_department')
            assert broken['id'] not in str(error.value)
        else:
            assert broken['id'] in str(error.value)
    assert data == before


def test_window_reads_check_cancellation_through_the_last_input():
    def cancel():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise TimeoutError('cancelled')

    data = {**rota(rest(1, 24), rule('duties_per_week', limit(4))), '_check_budget': cancel}
    for read in (duty_runs.context_padding, lambda d: quotas.applicable_policies(d, snapshot_window=True)):
        calls = 0
        with pytest.raises(TimeoutError, match='cancelled'):
            read(data)


@pytest.mark.parametrize('severity', ['mandatory', 'advisory'])
def test_overridden_weekly_hours_keep_linked_copies(severity):
    from tests.test_replaced_limits import DUTIES, limits, rota as replaced_rota

    rules = limits('hours a week', 48, DUTIES['a clinic'], severity)
    data = replaced_rota([], rules)
    _, found, _ = compare(data)
    assert any('_counted_scope' in p for p in found)
    assert {p['definition']['severity'] for p in found} == {severity}


def test_malformed_work_dates_are_not_hidden_by_empty_quota_discovery():
    data = rota(rule('duties_per_week', limit(5)), rest(1, 24))
    data['shifts'][0]['start'] = 'invalid'
    for read in (conditions.active_rules, duty_runs.context_padding, lambda d: quotas.applicable_policies(d, snapshot_window=True)):
        with pytest.raises(ValueError, match='Invalid isoformat'):
            read(data)


def test_bound_personal_quota_is_checked_before_selecting_window():
    from packages.contracts.schemas import PolicyDefinition
    from tests.test_rule_catalogue_v2_domain import converted
    from tests.test_rule_simplification import quota, rule as legacy_rule

    source = legacy_rule('Block', quota('2026-08-23', '2026-11-01', 6, 'maximum', 'duties'),
                         per_person=[{'person_id': PERSON, 'amount': 2}])
    source['definition'] = PolicyDefinition.model_validate(source['definition'], context={'historical': True}).model_dump(mode='json')
    _, converted_data, _ = converted([source])
    data = {**rota(), **converted_data}
    _, found, _ = compare(data)
    assert [p['definition']['rule']['amount'] for p in found] == [6, 2]
    data['scheduling_facts'][0]['data']['line']['settings']['block_quota']['ends_on'] = '2028-03-01'
    with pytest.raises(ValidationError, match='366'):
        quotas.applicable_policies(data, snapshot_window=True)


@pytest.mark.parametrize('legacy', [True, False])
def test_unrelated_malformed_maximum_still_refuses_both_window_reads(legacy):
    if legacy:
        broken = {'id': 'broken', 'department_id': 'd', 'status': 'active',
                  'definition': {'rule': {'kind': 'max_hours', 'hours': 40},
                                 'scope': {'conditions': {'match': 'all', 'conditions': [{}]}}}}
    else:
        broken = rule('duties_per_week', limit(-1))
    data = rota(rest(2, 12), broken)
    for read in (conditions.active_rules, duty_runs.context_padding, lambda d: quotas.applicable_policies(d, snapshot_window=True)):
        with pytest.raises(KeyError if legacy else ValidationError, match='field' if legacy else broken['id']):
            read(data)


def test_interleaved_versions_keep_their_original_quota_order():
    settings = block(starts_on='2026-01-01', window_alignment='calendar_week')
    earlier = counting('workload_limit', 2, limit(5, settings=settings), ends_on=CHANGE)
    middle = counting('workload_limit', 2, limit(6, settings=settings))
    later = counting('workload_limit', 2, limit(4, settings=settings), id=earlier['id'], revision=2, starts_on=CHANGE)
    data = rota(earlier, middle, later)
    _, found, _ = compare(data)
    assert [(p['id'], p['revision']) for p in found] == [(earlier['id'], 1), (middle['id'], 1), (earlier['id'], 2)]


def test_catalogue_quota_keeps_dated_neighbours_even_without_overrides():
    settings = block(starts_on='2026-01-01', window_alignment='calendar_week')
    weekly = counting('workload_limit', 2, limit(5, settings=settings),
                      limit(4, who=person(PERSON), starts_on=CHANGE, settings=settings))
    data = rota(weekly, rule('duties_per_week', limit(6)), rest(2, 12))
    _, found, _ = compare(data)
    assert any(p.get('_others') for p in found)
