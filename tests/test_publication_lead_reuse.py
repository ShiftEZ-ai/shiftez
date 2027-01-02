"""Resolve leadership rules once for immutable ledger work; every counted lead turn is unchanged."""
from copy import deepcopy
from unittest.mock import Mock

import pytest

from packages.domain import leadership, quotas, recurrence, reports
from tests.test_closure_rule_reads import catalogue_rule
from tests.test_schedule_score_scale import department


def test_department_lead_turns_reuse_rules_and_preserve_source(monkeypatch):
    data = department()
    data['shifts'] += deepcopy(data['shifts'][:100])
    for n, shift in enumerate(data['shifts']):
        shift['id'] = str(n)
        shift['participants'][0]['team_lead'] = True
    source = deepcopy(data)
    expected = {(s['id'], p['person_id']) for s in data['shifts'] for p in s['participants'] if p.get('team_lead')}
    calls, original = [], leadership.active_rules
    def counted(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(leadership, 'active_rules', counted)
    assert leadership.lead_turn_pairs(data) == expected
    assert len(calls) == 1
    assert data == source
    for shift in data['shifts']:
        shift['participants'][0]['team_lead'] = False
    calls.clear()
    assert leadership.lead_turn_pairs(data) == set() and not calls


@pytest.mark.parametrize('grouping', ['week', 'month'])
def test_grouped_workload_prepares_the_whole_counted_publication_once(monkeypatch, grouping):
    data = department()
    data.update(metric_version=reports.METRIC_VERSION, input_revision=7, availability_revision=3)
    data['workspace'].update(status='published', starts_on='2026-10-31', ends_on='2026-11-01')
    # Sunday is also the new month. The closed duty counts and shares a lead with the next duty.
    start, midnight, end = '2026-10-31T22:00:00+02:00', '2026-11-01T00:00:00+02:00', '2026-11-01T02:00:00+02:00'
    closed, active, excluded = data['shifts'][:3]
    data['shifts'] = [closed, active, excluded]
    lead, other = list(data['people'])[:2]
    for shift, begin in [(closed, start), (active, midnight), (excluded, start)]:
        shift.update(start=start, end=end, closed=shift is not active)
        shift['participants'] = [dict(shift['participants'][0], start=begin, end=end,
                                      person_id=lead, team_lead=True, overtime=shift is closed)]
    closure = catalogue_rule('closure', 'absence_closure', {'apply': {'value': None, 'level': 'mandatory'}},
                             {'absence_closure': {'exclude_from_workload_targets': False}})
    closure['definition']['rule']['lines'][0]['where']['conditions'] = [
        {'field': 'service_ids', 'op': 'any', 'values': closed['service_ids']}]
    leads = catalogue_rule('shared', 'team_leads', {'min': {'value': 1, 'level': 'mandatory'}},
                           {'team_lead_requirement': {'continuity': 'continuous', 'count_scope': 'concurrent_duties'}})
    data['policies'] = [dict(policy, department_id=data['department']['id']) for policy in (closure, leads)]
    data['quota_report'] = {'metric_version': quotas.METRIC_VERSION, 'source_publications': ['source'],
                            'rows': [{'person_id': lead, 'target_calculation': {'override_reason': 'private'}},
                                     {'person_id': other}]}
    before = deepcopy(data)
    timestamp = reports.aware(start)
    monkeypatch.setattr(reports, 'clock_now', lambda: timestamp)
    total = reports.workload(data, lead)
    calls = {}
    for module, name in [(recurrence, 'active_absence_closure_policies'), (recurrence, 'counts_in_workload_targets'),
                         (leadership, 'lead_turn_pairs'), (quotas, 'project_report')]:
        spy = Mock(wraps=getattr(module, name))
        monkeypatch.setattr(module, name, spy)
        calls[name] = spy

    report = reports.workload_breakdown(data, lead, grouping)
    assert data == before
    assert all(report[key] == value for key, value in total.items() if key != 'rows')
    assert report['quotas']['rows'] == [{'person_id': lead, 'target_calculation': {}}]
    assert 'source_publications' not in report['quotas']
    assert report['overtime_marked_shifts'] == 1
    assert [(row['period_start'], row['assignments'], row['lead_turns'], row['scheduled_hours'],
             row['planned_overtime_assignments'], row['planned_overtime_hours']) for row in report['rows']] == [
        ('2026-10-31', 1, 1, 2, 1, 2), ('2026-11-01', 1, 0, 2, 0, 2)]
    assert {name: spy.call_count for name, spy in calls.items()} == {
        'active_absence_closure_policies': 1, 'counts_in_workload_targets': len(data['shifts']),
        'lead_turn_pairs': 1, 'project_report': 1}
    assert calls['lead_turn_pairs'].call_args.args[1] == [closed, active]
