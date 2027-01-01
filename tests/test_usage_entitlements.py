from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from packages.domain.entitlements import evaluate_admission, quota_value, resource_for_job
from packages.domain.usage import JobUsage, summarise_usage
from .test_effective_entitlements import CURRENT, ORG, OTHER, OVERRIDE, SUB, TRIAL_OVERRIDE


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
    for bad in (True, '1', 0, -1, 1.5, 2**31):
        with pytest.raises(ValueError):
            quota_value({'solver_jobs': bad}, 'solver_jobs')
    assert quota_value({}, 'solver_jobs') is None
    assert not evaluate_admission('unknown', 0, None).allowed


@pytest.mark.parametrize(('subscribed', 'override', 'invalid'), [
    (True, {**OVERRIDE, 'choices': {'people': False}}, True),
    (False, {**OVERRIDE, 'choices': {'people': False}}, True),
    (False, {**OVERRIDE, 'organisation_id': OTHER}, True),
    (False, None, False),
    (False, {**OVERRIDE, 'choices': {'people': 1, 'departments': 1}}, False),
])
@pytest.mark.parametrize('growth', [None, 'added', 'former', 'department'])
def test_only_actual_growth_requires_valid_limits_after_locking(monkeypatch, subscribed, override, invalid, growth):
    from apps.api.errors import Problem
    from apps.api.services import billing

    calls = []
    before = {'leaving': (True, None), 'former': (False, None), 'added': None}

    class Changes:
        info = {'rota_organisation_id': ORG, 'plan_growth': {'people': before, 'departments': growth == 'department'}}

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name='sqlite'))

        def scalar(self, statement):
            assert 'FOR UPDATE' in str(statement)
            calls.append('lock')
            if subscribed:
                return SimpleNamespace(**CURRENT, id=SUB, terms={'limits': {}}, ends_on=None)
            return None

        def scalars(self, statement):
            calls.append('read back')
            return [growth] if growth in ('added', 'former') else []

        def execute(self, statement):
            assert statement.column_descriptions[0]['entity'] == billing.m.HierarchicalSetting
            calls.append('limits')
            row = SimpleNamespace(state='override', value=override, locked_by=None, compliance_floor_id=None)
            return SimpleNamespace(one_or_none=lambda: row if override is not None else None)

    monkeypatch.setattr(billing, 'local_today', lambda *_: date(2026, 1, 1))
    actor = SimpleNamespace(organisation_id=ORG, department_id=OTHER)
    if growth and invalid:
        with pytest.raises(Problem) as error:
            billing.require_room(Changes(), actor)
        assert error.value.code == 'ENTITLEMENT_INVALID'
    else:
        billing.require_room(Changes(), actor)
    assert calls == ['lock', 'read back'] + (['limits'] if growth else [])


@pytest.mark.parametrize('terms', [None, {}, {'interval': 'week'}, {'interval': ['year']}])
def test_invalid_paid_interval_denies_before_counting(monkeypatch, terms):
    from apps.api.services import organisation_usage

    row = SimpleNamespace(**CURRENT, terms=terms, ends_on=None)
    monkeypatch.setattr(organisation_usage, '_organisation', lambda *a, **kw: SimpleNamespace(timezone='UTC'))
    monkeypatch.setattr(organisation_usage.billing, '_subscription', lambda *_: row)
    denied = organisation_usage.admit_job(None, ORG, 'generation', when=datetime(2026, 1, 5, tzinfo=UTC))
    assert (denied.allowed, denied.code, denied.period_start, denied.period_end) == (
        False, 'ENTITLEMENT_INVALID', None, None)


def test_valid_interval_does_not_mask_period_calculation_errors(monkeypatch):
    from apps.api.services import organisation_usage

    row = SimpleNamespace(**CURRENT, terms={'interval': 'year'}, ends_on=None)
    monkeypatch.setattr(organisation_usage, '_organisation', lambda *a, **kw: SimpleNamespace(timezone='UTC'))
    monkeypatch.setattr(organisation_usage.billing, '_subscription', lambda *_: row)

    def broken_period(anchor, interval, day):
        raise KeyError('unrelated')

    monkeypatch.setattr(organisation_usage.billing, 'period', broken_period)
    with pytest.raises(KeyError, match='unrelated'):
        organisation_usage.admit_job(None, ORG, 'generation', when=datetime(2026, 1, 5, tzinfo=UTC))


@pytest.mark.parametrize(('override', 'limit', 'code'), [
    (None, 2, 'OK'),
    ({**OVERRIDE, 'choices': {'solver_jobs': 1}}, 1, 'ENTITLEMENT_QUOTA_EXCEEDED'),
    ({**OVERRIDE, 'choices': {'solver_jobs': None}}, None, 'OK'),
    ({**OVERRIDE, 'subscription_id': OTHER, 'choices': {'solver_jobs': 1}}, 2, 'OK'),
    ({**TRIAL_OVERRIDE, 'agreement': CURRENT['agreement'], 'choices': {'solver_jobs': 1}}, 2, 'OK'),
    ({**OVERRIDE, 'organisation_id': OTHER}, None, 'ENTITLEMENT_INVALID'),
    ({**OVERRIDE, 'choices': {'solver_jobs': False}}, None, 'ENTITLEMENT_INVALID'),
])
def test_admission_locks_the_tenant_before_counting(monkeypatch, override, limit, code):
    from apps.api.services import organisation_usage

    calls = []

    class FakeDB:
        info = {'rota_organisation_id': ORG}

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name='sqlite'))

        def scalar(self, statement):
            entity = statement.column_descriptions[0]['entity']
            if entity == organisation_usage.m.Organisation:
                calls.append(('organisation', 'FOR UPDATE' in str(statement)))
                return SimpleNamespace(timezone='UTC')
            assert entity == organisation_usage.m.OrganisationSubscription
            return SimpleNamespace(**CURRENT, id=SUB, ends_on=None,
                                   terms={'interval': 'year', 'limits': {'solver_jobs': 2}})

        def execute(self, statement):
            assert statement.column_descriptions[0]['entity'] == organisation_usage.m.HierarchicalSetting
            calls.append('setting')
            row = SimpleNamespace(state='override', value=override, locked_by=None, compliance_floor_id=None)
            return SimpleNamespace(one_or_none=lambda: row if override is not None else None)

    monkeypatch.setattr(organisation_usage, 'bind_organisation', lambda _db, _org: calls.append('bind'))
    monkeypatch.setattr(organisation_usage, '_job_count',
                        lambda *_args, **_kwargs: calls.append('count') or 1)

    decision = organisation_usage.admit_job(FakeDB(), ORG, 'generation', when=datetime(2026, 1, 5, tzinfo=UTC))
    assert (decision.period_start, decision.period_end) == (date(2026, 1, 1), date(2027, 1, 1))
    assert (decision.allowed, decision.limit, decision.code) == (code == 'OK', limit, code)
    assert calls == ['bind', ('organisation', True), 'setting'] + (['count'] if limit is not None else [])
