"""Synthetic parity and safety contracts for the opt-in primary read."""
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import date, timedelta

import pytest

from apps.api.services.primary_continuity import _comparison, _select, continuity_horizons
from apps.api.snapshots import SNAPSHOT_WINDOW_PADDING, snapshot_window
from packages.domain.accounting_calendars import AccountingCalendar
from packages.domain.duty_runs import rest_tail_days
from packages.domain.period_continuity import SchedulePeriodRef, UnplannedGap, resolve_continuity_window
from packages.domain.time import aware, local_midnight

pytestmark = pytest.mark.unit

TARGET = SchedulePeriodRef('target', 'org', 'unit', date(2026, 3, 10), date(2026, 3, 12),
                           'primary', 'draft', 2, 'base')
DAY = timedelta(days=1)


def snapshot(*rules, zone='UTC'):
    return {'organisation': {'id': 'org', 'timezone': zone},
            'workspace': {'id': 'target', 'department_id': 'unit', 'starts_on': '2026-03-10', 'ends_on': '2026-03-12'},
            'shifts': [], 'policies': [
                {'id': str(n), 'status': 'active', 'department_id': 'unit', 'name': 'Synthetic',
                 'definition': {'severity': 'mandatory', 'scope': {}, 'rule': rule}}
                for n, rule in enumerate(rules)]}


@pytest.mark.parametrize('rule,days', [
    ({'kind': 'block_quota', 'starts_on': '2026-02-01', 'ends_on': '2026-04-01',
      'comparison': 'maximum', 'metric': 'duties', 'amount': 4}, 59),
    ({'kind': 'block_quota', 'starts_on': '2026-03-09', 'ends_on': '2026-03-14',
      'comparison': 'maximum', 'metric': 'duties', 'amount': 4,
      'window_alignment': 'fixed', 'window_days': 56}, 56),
    ({'kind': 'rest_after_duty_run', 'assignment_type_ids': ['night'], 'run_days': 31, 'hours': 168},
     31 + rest_tail_days(168)),
    ({'kind': 'max_consecutive_days', 'maximum': 30, 'overtime_extension_days': 14}, 44),
    ({'kind': 'min_rest', 'hours': 168}, SNAPSHOT_WINDOW_PADDING.days),
])
def test_both_horizons_keep_the_full_nominal_rule_and_safety_padding(rule, days):
    data = snapshot(rule)
    before = deepcopy(data)
    assert continuity_horizons(TARGET, data) == (days, days)
    assert data == before
    data['policies'][0]['status'] = 'proposed'
    assert continuity_horizons(TARGET, data) == (SNAPSHOT_WINDOW_PADDING.days,) * 2


def test_calendar_override_and_return_to_organisation_default():
    org = AccountingCalendar('a', 'org', None, 'hours', 'fixed_cycle', 'UTC', 0,
                             cycle_days=70, anchor_on='2026-01-01')
    department = replace(org, id='b', department_id='unit', cycle_days=42)
    calendars = [org, replace(org, id='c', department_id='other', cycle_days=111),
                 replace(org, id='d', organisation_id='other', cycle_days=133),
                 replace(org, id='e', slug='future', effective_from=TARGET.ends_on, cycle_days=88)]
    assert continuity_horizons(TARGET, snapshot(), [*calendars, department]) == (42, 42)
    changed = replace(department, effective_to=TARGET.starts_on + DAY)
    assert continuity_horizons(TARGET, snapshot(), [*calendars, changed]) == (70, 70)


def test_elapsed_padding_rounds_outward_across_clock_change_and_rejects_truncated_inputs():
    zone = 'America/New_York'
    data = snapshot(zone=zone)
    horizons = continuity_horizons(TARGET, data)
    assert horizons == (33, 32)
    window = resolve_continuity_window(TARGET, horizons, [])
    lo, hi = snapshot_window(TARGET, zone)
    assert local_midnight(window.lookback[0], zone) <= lo
    assert local_midnight(window.lookahead[1], zone) >= hi
    with pytest.raises(ValueError, match='Incomplete quota context'):
        continuity_horizons(TARGET, {**data, 'quota_context': {'limit_exceeded': True}})


def duty(key, workspace, start, person='private-person'):
    end = (aware(start) + timedelta(hours=3)).isoformat()
    return {'id': key, 'workspace_id': workspace, 'start': start, 'end': end,
            'participants': [{'id': 'seat-' + key, 'person_id': person, 'start': start, 'end': end}],
            'cancellation_reason': 'private-reason'}


def test_partial_publication_masks_only_its_start_days_even_across_dst_and_both_boundaries():
    draft = replace(TARGET, period_id='draft', starts_on=date(2026, 3, 6), ends_on=TARGET.starts_on)
    issued = replace(draft, period_id='issued', status='published', starts_on=date(2026, 3, 8),
                     ends_on=date(2026, 3, 9))
    future = replace(TARGET, period_id='future', starts_on=TARGET.ends_on, ends_on=date(2026, 3, 14))
    ignored = [replace(future, period_id='sandbox', lane='what_if'),
               replace(future, period_id='other', department_id='other'),
               replace(future, period_id='tenant', organisation_id='other'),
               replace(future, period_id='discarded', status='archived')]
    periods = {p.period_id: p for p in [*ignored, future, draft, issued]}
    window = resolve_continuity_window(TARGET, (4, 3), periods.values())
    assert [s.period_id for s in window.segments] == ['draft', 'issued', 'draft', 'future']
    assert window.unplanned_gaps == (UnplannedGap(future.ends_on, future.ends_on + DAY, 'lookahead'),)
    rows = [duty('overnight', 'draft', '2026-03-08T04:59Z'),
            duty('superseded', 'draft', '2026-03-08T05:00Z'),
            duty('actual', 'issued', '2026-03-08T05:00Z'),
            duty('still-covered', 'draft', '2026-03-09T03:59Z'),
            duty('after', 'draft', '2026-03-09T04:00Z'),
            duty('inside', 'draft', '2026-03-10T04:00Z'),
            duty('next', 'future', '2026-03-12T04:00Z'),
            duty('outside', 'future', '2026-03-14T04:00Z')]
    chosen = _select(window, periods, rows, 'America/New_York')
    assert [r['id'] for r in chosen] == ['overnight', 'actual', 'after', 'next']
    assert [p.period_id for p in window.covering_periods] == ['draft', 'issued', 'future']


def test_only_selected_dependencies_are_bound_and_parity_counts_changes_without_disclosing_rows():
    first = TARGET.starts_on - 3 * DAY
    earlier = replace(TARGET, period_id='earlier', starts_on=first, ends_on=first + DAY, revision=8)
    empty = replace(TARGET, period_id='empty', starts_on=TARGET.ends_on, ends_on=TARGET.ends_on + DAY)
    shared = replace(TARGET, period_id='shared', department_id='other', status='published')
    periods = {p.period_id: p for p in [earlier, empty, shared]}
    window = resolve_continuity_window(TARGET, (3, 1), periods.values())
    assert window.incomplete_context and window.unplanned_gaps[0].code == 'unplanned_gap'
    assert window.unplanned_gaps == (UnplannedGap(first + DAY, TARGET.starts_on, 'lookback'),)
    rows = [duty('one', 'earlier', '2026-03-07T09:00Z'), duty('two', 'shared', '2026-03-11T10:00Z')]
    data = {'shifts': [duty('own', 'target', '2026-03-10T07:00Z'), *rows]}
    before = deepcopy(data)
    equal = _comparison(TARGET, data, window, periods, rows)
    assert equal.same_duties and equal.window.incomplete_context
    assert [(d.period_id, d.revision) for d in equal.context_deps] == [('earlier', 8), ('empty', 2), ('shared', 2)]
    assert all(len(d.content_fingerprint) == 64 for d in equal.context_deps)
    assert 'private' not in str(asdict(equal))
    different = _comparison(TARGET, data, window, periods,
                            [duty('one', 'earlier', '2026-03-07T09:00Z', 'changed')])
    assert (different.changed, different.manual_only, different.automatic_only) == (1, 1, 0)
    assert different.context_deps[0] != equal.context_deps[0]
    assert data == before


@pytest.mark.parametrize('side', ['lookback', 'lookahead'])
def test_extended_series_use_batched_absences_but_keep_issued_state(monkeypatch, side):
    from apps.api import snapshots
    from apps.api.services.primary_continuity import _project

    data = snapshot() | {'people': {'away': {}, 'present': {}, 'issued': {}}, 'availability': [], 'rotations': []}
    calendar = AccountingCalendar('a', 'org', None, 'long', 'fixed_cycle', 'UTC', 0,
                                  cycle_days=70, anchor_on='2026-01-01')
    day = TARGET.ends_on + 45 * DAY if side == 'lookahead' else TARGET.starts_on - 45 * DAY
    adjacent = replace(TARGET, period_id='adjacent', starts_on=day, ends_on=day + DAY)
    window = resolve_continuity_window(TARGET, continuity_horizons(TARGET, data, [calendar]), [adjacent])
    assert window.covering_periods == (adjacent,)

    def series(pid):
        row = duty(pid, 'adjacent', f'{day}T09:00Z', pid)
        row['series_snapshot'] = {'definition': {'usual_assignees_fixed': True, 'default_person_ids': [pid],
                                                 'capacity_slot_absence_closure': True}}
        return row

    rows = [series('away'), series('present'),
            dict(series('issued'), series_state_frozen=True, closed=True, closure_reason='issued')]
    before = deepcopy((data, rows))
    calls = []

    def read(db, departments, people, lo, hi, zone):
        calls.append((departments, people, lo, hi, zone))
        return [{'id': 'leave', 'person_id': 'away', 'start': lo.isoformat(), 'end': hi.isoformat()}]

    monkeypatch.setattr(snapshots, 'series_availability', read)
    away, present, issued = _project(None, TARGET, data, ['unit'], rows)
    assert calls == [(['unit'], ['away', 'present'], aware(rows[0]['start']), aware(rows[0]['end']), 'UTC')]
    assert away['closed'] and away['capacity_absence']['closed_session']
    assert away['usual_assignee_unavailability'] == [
        {'person_id': 'away', 'codes': ['UNAVAILABLE'], 'fully_unavailable': True}]
    assert not present['closed'] and present['usual_assignee_unavailability'] == []
    assert issued == rows[2]
    assert (data, rows) == before
