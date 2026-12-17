"""The minimum shortfall precheck: one credit reader per metric, windowed session reads and the solver's scope."""
import copy
from datetime import datetime, timedelta, timezone
import random
from typing import get_args

import pytest

from packages.contracts.schemas import QuotaMetric
from packages.domain import finding_causes, quotas
from packages.domain.cp_sat import generate
from packages.domain.finding_causes import METRIC_CREDIT, SessionWindows, metric_credit, quota_shortfalls
from packages.domain.time import overlaps
from packages.domain.validation import evaluate
from .test_finding_causes import cause_data, cause_snapshot, type_definition, uid  # noqa: F401 - pytest fixtures
from .test_quota_working_day_proration import add_quota, working_data  # noqa: F401 - pytest fixture

UTC = timezone.utc
AT = datetime(2026, 10, 3, 8, tzinfo=UTC)


@pytest.mark.parametrize('metric', get_args(QuotaMetric))
def test_every_quota_metric_has_its_own_credit(metric):
    got = {'duty': True, 'session_units': 0.5, 'intervals': [(AT, AT + timedelta(hours=3))],
           'credits': 7.5, 'weekends': {'2026-10-03'}}
    expected = {'duties': 1, 'lead_turns': 1, 'session_units': 0.5, 'scheduled_hours': 3, 'reserved_hours': 3,
                'workload_credit': 7.5, 'training_credit': 7.5, 'weekends': {'2026-10-03'}}
    assert metric_credit(metric, got) == expected[metric]
    assert metric_credit(metric, None) == (set() if metric == 'weekends' else 0)


def test_credit_readers_match_the_metric_type_and_refuse_an_unknown_metric():
    assert set(METRIC_CREDIT) == set(get_args(QuotaMetric))
    with pytest.raises(KeyError):
        metric_credit('unknown_metric', None)


def test_session_windows_match_a_full_scan_in_snapshot_order():
    pick = random.Random(2019)
    shifts = {}
    for n in range(300):
        start = AT + timedelta(minutes=30 * pick.randrange(-400, 400))
        shifts[f's{n}'] = {'start': start.isoformat(), 'assignment_type_id': pick.choice('abc'),
                           'end': (start + timedelta(minutes=30 * pick.randrange(1, 60))).isoformat()}
    windows = SessionWindows(shifts)
    for _ in range(200):
        a = AT + timedelta(hours=pick.randrange(-220, 220))
        b = a + timedelta(hours=pick.randrange(1, 200))
        types = pick.choice([[], ['a'], ['b', 'c'], ['d']])
        assert windows.overlapping(types, a, b) == [
            sid for sid, s in shifts.items() if (not types or s['assignment_type_id'] in types)
            and overlaps(a, b, datetime.fromisoformat(s['start']), datetime.fromisoformat(s['end']))]


def _short(data, pid):
    type_definition(data, requirements=[])
    second = {**copy.deepcopy(data['shifts'][0]), 'id': uid('second-precheck-duty'),
              'start': '2026-09-29T08:00:00+02:00', 'end': '2026-09-29T12:00:00+02:00'}
    data['shifts'].append(second)
    data['focus_ids'].append(second['id'])
    return add_quota(data, pid, amount=3, proration_basis='countable_session_days')


def test_precheck_reads_only_sessions_that_can_overlap_each_window(working_data, monkeypatch):
    data, pid = working_data
    _short(data, pid)
    calls = []

    def counted(*args):
        calls.append(args)
        return overlaps(*args)

    monkeypatch.setattr(finding_causes, 'overlaps', counted)
    rows = quota_shortfalls(copy.deepcopy(data))
    baseline = len(calls)
    assert [(r['code'], r['required'], r['possible']) for r in rows] == [('PERSON_MINIMUM_SHORTFALL', 3, 2)]

    later = copy.deepcopy(data)
    for day in range(10, 30):
        later['shifts'].append({**copy.deepcopy(data['shifts'][0]), 'id': uid(f'later-duty-{day}'),
                                'start': f'2026-10-{day}T08:00:00+02:00', 'end': f'2026-10-{day}T12:00:00+02:00'})
    calls.clear()
    snapshot = copy.deepcopy(later)
    assert quota_shortfalls(later) == rows
    # Sessions far outside the week are never read, and the caller's snapshot is unchanged.
    assert len(calls) == baseline
    assert later == snapshot


def test_precheck_scope_check_sees_the_full_policy_list(working_data):
    data, pid = working_data
    ceiling = add_quota(data, pid, comparison='maximum', amount=10)
    ceiling = {**ceiling, 'id': uid('working-day-ceiling')}
    _short(data, pid)
    data['policies'].append(ceiling)
    assert [r['code'] for r in quota_shortfalls(copy.deepcopy(data))] == ['PERSON_MINIMUM_SHORTFALL']
    # The solver's quota report stops at its policy limit over every rule, not only the minima; so does the precheck.
    data['quota_policy_limit'] = 1
    assert quota_shortfalls(data) == []


def _unresolvable(monkeypatch, rule):
    """Leave one rule's proration unresolved, as missing schedule data would."""
    real = quotas.window_proration

    def window_proration(data, policy, *args, **kwargs):
        if policy['id'] == rule['id']:
            raise quotas.ProrationUnresolvedError('Synthetic unresolved proration', reason='missing_schedule_data')
        return real(data, policy, *args, **kwargs)
    monkeypatch.setattr(quotas, 'window_proration', window_proration)


def _extra_rule(data, pid, name, **changes):
    return {**add_quota(data, pid, **changes), 'id': uid(name)}


def _stops(data):
    """Whether the precheck and the search each stop on the quota report, from the same snapshot."""
    precheck = quota_shortfalls(copy.deepcopy(data))
    result = generate(copy.deepcopy(data), 5, feasibility_only=True)
    return precheck, result


def test_precheck_stops_on_an_in_scope_unresolved_target_like_the_search(working_data, monkeypatch):
    data, pid = working_data
    short = _short(data, pid)
    target = _extra_rule(data, pid, 'unresolved-target', comparison='target', amount=2)
    data['policies'] = [short, target]
    _unresolvable(monkeypatch, target)
    precheck, result = _stops(data)
    assert result['status'] == 'invalid_inputs'
    assert {i['code'] for i in result['issues']} == {'QUOTA_PRORATION_UNRESOLVED'}
    assert precheck == []


def test_precheck_continues_past_an_out_of_scope_unresolved_minimum_like_the_search(working_data, monkeypatch):
    data, pid = working_data
    short = _short(data, pid)
    data['workspace']['ends_on'] = '2026-10-11'
    later = _extra_rule(data, pid, 'unresolved-later-minimum', amount=2, starts_on='2026-10-07', ends_on='2026-10-11')
    data['policies'] = [short, later]
    _unresolvable(monkeypatch, later)
    precheck, result = _stops(data)
    assert result['status'] != 'invalid_inputs', result
    assert [i['code'] for i in result['outside_scope_issues']] == ['QUOTA_PRORATION_UNRESOLVED']
    assert [(r['code'], r['rule_ids'], r['required'], r['possible']) for r in precheck] == [
        ('PERSON_MINIMUM_SHORTFALL', [short['id']], 3, 2)]


def test_an_approved_exception_does_not_stop_the_precheck_or_the_search(working_data, monkeypatch):
    data, pid = working_data
    short = _short(data, pid)
    data['workspace']['ends_on'] = '2026-10-11'
    later = _extra_rule(data, pid, 'unresolved-later-minimum', amount=2, starts_on='2026-10-07', ends_on='2026-10-11')
    excepted = _extra_rule(data, pid, 'excepted-minimum', amount=5)
    excepted['definition']['exception_allowed'] = True
    data['policies'] = [short, later, excepted]
    data['exceptions'].append({'id': uid('approved-minimum-exception'), 'status': 'approved', 'person_id': pid,
                               'policy_id': excepted['id'], 'policy_revision': excepted['revision'],
                               'starts_on': '2026-09-27', 'ends_on': '2026-10-04'})
    _unresolvable(monkeypatch, later)
    assert 'RULE_EXCEPTION' in {f['code'] for f in evaluate(copy.deepcopy(data))['findings']}
    precheck, result = _stops(data)
    assert result['status'] != 'invalid_inputs', result
    assert [i['code'] for i in result['outside_scope_issues']] == ['QUOTA_PRORATION_UNRESOLVED']
    assert [(r['code'], r['rule_ids'], r['required'], r['possible']) for r in precheck] == [
        ('PERSON_MINIMUM_SHORTFALL', [short['id']], 3, 2)]
