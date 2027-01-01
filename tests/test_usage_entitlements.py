from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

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


def test_usage_keeps_zero_and_short_measurements_separate_from_estimates():
    jobs = [JobUsage(str(i), 'generation', 'succeeded', search_seconds=seconds, estimated_seconds=2)
            for i, seconds in enumerate((1e16, 1, 1, 0, None))]
    summary = summarise_usage(jobs)
    assert summary['search_seconds'] == {
        'measured': 4, 'estimated': 1, 'missing': 0, 'total': 1e16 + 2, 'estimated_total': 2,
    }


def test_usage_never_infers_cost_from_partial_or_zero_measurements():
    from pydantic import ValidationError
    from packages.contracts.schemas import UsageSummary

    missing = JobUsage('a', 'generation', 'queued')
    complete = JobUsage('b', 'generation', 'succeeded', 1, queue_seconds=0, preparation_seconds=0, search_seconds=0)
    for jobs in ([], [missing], [complete], [missing, complete]):
        summary = summarise_usage(jobs)
        assert summary['rate_status'] == 'unavailable' and summary['estimated_cost'] is None
        UsageSummary.model_validate(summary)
        for invalid in ({'estimated_cost': 0}, {'rate_status': 'verified'}):
            with pytest.raises(ValidationError):
                UsageSummary.model_validate(summary | invalid)


def test_reservations_follow_the_canonical_job_receipt_without_adding_retries():
    reading = JobUsage('a', 'score_check', 'completed', 1, queue_seconds=3, ai_call_reservations=2)
    summary = summarise_usage([reading, reading])
    assert summary['ai_call_reservations'] == 2
    assert summary['jobs'] == 1 and summary['retries'] == 0
    assert summary['queue_seconds']['total'] == 3


def test_usage_page_and_period_share_one_stream_of_job_measurements(monkeypatch):
    from sqlalchemy.dialects import postgresql
    from apps.api.services import organisation_usage
    from packages.contracts.schemas import OrganisationUsage

    now = datetime(2026, 1, 1, tzinfo=UTC)
    queries = []

    class FakeDB:
        def get_bind(self):
            return SimpleNamespace(dialect=postgresql.dialect())

        def execute(self, query):
            queries.append(query)
            return nullcontext(SimpleNamespace(
                id=str(i), ai=False, kind='generation', status='failed', attempts=2, created_at=now,
                history=[{'attempt': 1, 'started_at': (now + timedelta(seconds=1)).isoformat()}],
                preparation=0, search=i, ai_call_reservations=0) for i in range(205))

    monkeypatch.setattr(organisation_usage, '_organisation', lambda db, org: SimpleNamespace(id=org, timezone='UTC'))
    monkeypatch.setattr(organisation_usage.billing, '_subscription', lambda db, org: None)
    reply = organisation_usage.organisation_usage(FakeDB(), 'org', starts=now.date(), limit=10, offset=200)
    usage = OrganisationUsage.model_validate(reply)
    query, = queries
    assert 0 < query.get_execution_options()['yield_per'] < 205
    assert usage.jobs == usage.retries == 5
    assert usage.search_seconds.total == sum(range(200, 205))
    totals = usage.period_totals
    for summary in (usage, totals):
        assert summary.ai_call_reservations == 0
        assert summary.rate_status == 'unavailable' and summary.estimated_cost is None
    assert totals.jobs == totals.retries == usage.pagination['total'] == 205
    assert totals.search_seconds.total == sum(range(205))
    assert totals.queue_seconds.total == 205 and totals.preparation_seconds.total == 0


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
    for bad in (True, '1', 0, -1, 1.5, 2**31):
        with pytest.raises(ValueError):
            quota_value({'solver_jobs': bad}, 'solver_jobs')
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
