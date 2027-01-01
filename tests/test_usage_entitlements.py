import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from packages.contracts import schemas as s
from packages.domain.entitlements import JOB_RESOURCES, evaluate_admission, quota_value, resource_for_job
from packages.domain.usage import JobUsage, summarise_usage


def test_plan_quota_labels_and_count_bounds_in_both_clients():
    quotas = s.PLAN_QUOTA_LIMITS
    assert quotas.keys() == set(JOB_RESOURCES.values())
    assert quotas.keys().isdisjoint(s.PLAN_LIMITS)
    assert [*s.PLAN_LIMITS, *quotas] == list(s.PlanLimitValues.model_fields)

    apps = Path(__file__).resolve().parents[1] / 'apps'
    classic = (apps / 'web/src/generated.ts').read_text(encoding='utf-8')
    v2 = (apps / 'web-v2/src/contracts/types.ts').read_text(encoding='utf-8')
    limits = json.loads(v2.split('export const LIMITS = ', 1)[1].split(' as const;', 1)[0])
    for name, expected in [('PLAN_QUOTA_LIMITS', quotas), ('PLAN_COUNT_LIMITS', s.PLAN_COUNT_LIMITS)]:
        assert f'export const {name} = {json.dumps(expected)} as const;' in classic
        assert limits[name] == expected


@pytest.mark.parametrize('resource', s.PlanLimitValues.model_fields)
def test_plan_count_bounds_match_strict_nullable_validation(resource):
    low, high = s.PLAN_COUNT_LIMITS['min'], s.PLAN_COUNT_LIMITS['max']
    assert (low, high) == (1, s.MAX_DB_INT)
    for value in (None, low, high):
        assert quota_value({resource: value}, resource) == value
    for bad in (True, str(low), low - 1, -1, 1.5, high + 1):
        with pytest.raises(ValueError):
            quota_value({resource: bad}, resource)


def test_usage_receipts_are_idempotent_and_missing_measurements_are_explicit():
    final = JobUsage('job-1', 'generation', 'succeeded', 2, queue_seconds=3, receipt_id='r2')
    duplicate = JobUsage('job-1', 'generation', 'succeeded', 2, queue_seconds=999, receipt_id='r2')
    other = JobUsage('job-2', 'validation', 'queued', 0, estimated_seconds=8)
    summary = summarise_usage([final, duplicate, other])
    assert summary['jobs'] == 2
    assert summary['retries'] == 1
    assert summary['queue_seconds'] == {
        'measured': 1, 'estimated': 1, 'missing': 0, 'total': 3.0, 'estimated_total': 8.0,
    }


@pytest.mark.parametrize(('used', 'limit', 'allowed', 'code'), [
    (0, 1, True, 'OK'), (1, 1, False, 'ENTITLEMENT_QUOTA_EXCEEDED'),
    (2, 1, False, 'ENTITLEMENT_QUOTA_EXCEEDED'),
])
def test_admission_under_at_and_over_quota(used, limit, allowed, code):
    result = evaluate_admission('solver_jobs', used, limit, period_start=date(2026, 1, 1), period_end=date(2026, 2, 1))
    assert (result.allowed, result.code) == (allowed, code)


def test_job_resource_mapping_and_invalid_rows_fail_closed():
    assert resource_for_job('generation') == 'solver_jobs'
    assert resource_for_job('score_check') == 'ai_jobs'
    assert resource_for_job('planner_preview') == 'api_jobs'
    assert resource_for_job('unknown') is None
    assert quota_value({}, 'solver_jobs') is None
    assert not evaluate_admission('unknown', 0, None).allowed


def test_admission_locks_the_tenant_before_counting(monkeypatch):
    from apps.api.services import organisation_usage

    calls = []

    class FakeDB:
        def scalar(self, statement):
            if statement.column_descriptions[0]['entity'] == organisation_usage.m.Organisation:
                calls.append(('organisation', 'FOR UPDATE' in str(statement)))
                return SimpleNamespace(timezone='UTC')
            return SimpleNamespace(terms={'limits': {'solver_jobs': 2}})

    monkeypatch.setattr(organisation_usage, 'bind_organisation', lambda _db, _org: calls.append('bind'))
    monkeypatch.setattr(organisation_usage, '_period',
                        lambda _db, _org, _starts, _ends, when=None: (date(2026, 1, 1), date(2026, 2, 1)))
    monkeypatch.setattr(organisation_usage, '_job_count',
                        lambda *_args, **_kwargs: calls.append('count') or 0)

    decision = organisation_usage.admit_job(FakeDB(), 'org-1', 'generation')
    assert decision.allowed
    assert calls[:2] == ['bind', ('organisation', True)]
    assert calls.index(('organisation', True)) < calls.index('count')
