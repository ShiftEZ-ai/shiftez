from datetime import date

import pytest

from packages.domain.entitlements import evaluate_admission, quota_value, resource_for_job
from packages.domain.usage import JobUsage, summarise_usage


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
    assert resource_for_job('unknown') == 'api_jobs'
    assert quota_value({'solver_jobs': True}, 'solver_jobs') is None
    assert not evaluate_admission('unknown', 0, None).allowed
