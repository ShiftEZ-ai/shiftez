"""Effective limits apply to usage and growth, never to the agreed price or plan."""
import json
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.errors import Problem
from apps.api.services import billing, hierarchical_settings
from apps.api.services.organisation_usage import admit_job
from packages.contracts import schemas as s

from .clock_support import freeze_clock
from .test_billing_plans import PLAN, REASON, add_person, choose, people, save_person, save_plan, shift_dates, today_of
from .test_department_create import name_test_administrators, payload, preview, token
from .test_effective_entitlements import OTHER as FOREIGN_ID, OVERRIDE, SNAPSHOT
from .test_organisation_isolation import OTHER, tenants  # noqa: F401
from .test_organisation_usage import CREATED, add_job
from .test_postgres_roles import runtime  # noqa: F401


def _binding(row):
    return {'organisation_id': row.organisation_id, 'subscription_id': row.id, 'agreement': row.agreement,
            **({'phase': 'trial', 'trial_revision': row.revision} if row.activated_on is None else {'phase': 'paid'})}


def _setting(org, payload_value, **changes):
    return m.HierarchicalSetting(**{'organisation_id': org, 'scope_type': 'organisation', 'scope_id': org,
                                    'setting_key': billing.ENTITLEMENT_SETTING, 'state': 'override',
                                    'value': payload_value, **changes})


def _override(h, **values):
    org = h.seed['organisation_id']
    with transaction(h.app.state.engine, write=True) as db:
        row = billing._subscription(db, org)
        db.add(_setting(org, {**_binding(row), **values}))


def test_growth_uses_the_override_without_changing_agreed_terms_or_available_plans(h):
    initial = people(h)
    choose(h, save_plan(h, limits={'people': initial}), trial=True)
    before = h.get('billing', '/api/billing')
    assert add_person(h, status=409)['code'] == 'PLAN_LIMIT_REACHED'
    _override(h, choices={'people': initial + 1})
    add_person(h)
    assert add_person(h, 'Another synthetic colleague', status=409)['code'] == 'PLAN_LIMIT_REACHED'
    current = h.get('billing', '/api/billing')
    assert current['usage']['people'] == {'used': initial + 1, 'limit': initial + 1}
    assert current['subscription'] == before['subscription']
    assert current['plans'] == before['plans']
    assert h.get('staff', '/api/billing', status=403)['error']['code'] == 'FORBIDDEN'
    shift_dates(h, 14)
    assert add_person(h, 'After expiry', status=409)['code'] == 'PLAN_ENDED'


def test_department_preview_and_commit_recheck_the_effective_limit(h):
    name_test_administrators(h)
    choose(h, save_plan(h, limits={'departments': 2}), trial=True)
    value = payload(h)
    fingerprint = token(h, value)
    _override(h, choices={'departments': 1})
    denied = h.command('operator', 'department.create', value, expected_fingerprint=fingerprint, status=409)
    assert denied['error']['code'] == 'PLAN_LIMIT_REACHED'
    assert preview(h, value, status=409)['error']['code'] == 'PLAN_LIMIT_REACHED'
    assert h.get('billing', '/api/billing')['usage']['departments'] == {'limit': 1, 'used': 1}


def test_trial_revision_expires_an_override_and_a_paid_revision_keeps_it(h):
    plan = save_plan(h, limits={'departments': 4})
    choose(h, plan, trial=True)
    _override(h, choices={'departments': 2})

    def limit():
        return h.get('billing', '/api/billing')['usage']['departments']['limit']

    assert limit() == 2
    choose(h, save_plan(h, name='Second synthetic plan', limits={'departments': 5}), trial=True)
    assert limit() == 5
    choose(h, plan, trial=True)
    assert limit() == 4
    paid = choose(h, plan)['subscription']
    assert limit() == 4
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.OrganisationSubscription, paid['id'])
        db.scalar(select(m.HierarchicalSetting)).value = {**_binding(row), 'choices': {'departments': None}}
    h.command('billing', 'billing.subscription.end', {'reason': REASON}, paid['id'], paid['revision'])
    assert limit() is None
    choose(h, save_plan(h, name='New agreement', limits={'departments': 3}))
    assert limit() == 3


def test_job_snapshot_and_choices_apply_at_the_period_boundary_and_exclude_the_claim(h, monkeypatch):
    now = freeze_clock(monkeypatch, CREATED)
    org = h.seed['organisation_id']
    choose(h, save_plan(h, limits={'solver_jobs': 3, 'ai_jobs': 1}))
    plan = {**SNAPSHOT, 'limits': {**SNAPSHOT['limits'], 'solver_jobs': 1, 'api_jobs': 2}}
    _override(h, plan=plan, choices={'ai_jobs': None})
    with transaction(h.app.state.engine, write=True) as db:
        add_job(db, h.seed['department_id'], h.seed['identities']['admin'], 'succeeded', 1)
        db.flush()
        job_id = db.scalar(select(m.Job.id).where(m.Job.kind == 'generation'))
        denied = admit_job(db, org, 'generation', when=now)
        assert (denied.code, denied.used, denied.limit) == ('ENTITLEMENT_QUOTA_EXCEEDED', 1, 1)
        assert (denied.period_start, denied.period_end) == (date(2026, 10, 1), date(2026, 11, 1))
        claim = admit_job(db, org, 'generation', when=now, exclude_job_id=job_id)
        assert (claim.allowed, claim.used, claim.limit) == (True, 0, 1)
        assert admit_job(db, org, 'validation', when=now).limit == 2
        assert admit_job(db, org, 'score_check', when=now).limit is None
        following = admit_job(db, org, 'generation', when=now.replace(month=11))
        assert (following.allowed, following.used, following.limit) == (True, 0, 1)


def test_only_exact_organisation_scope_counts_and_reset_has_no_fallback(h):
    org = h.seed['organisation_id']
    choose(h, save_plan(h, limits={'departments': 3}), trial=True)
    with transaction(h.app.state.engine, write=True) as db:
        row = billing._subscription(db, org)
        value = {**_binding(row), 'choices': {'departments': 1}}
        db.add_all([
            m.InstallationSetting(setting_key=billing.ENTITLEMENT_SETTING, value=value),
            _setting(org, value, scope_type='department', scope_id=h.seed['department_id']),
            _setting(org, value, scope_id=FOREIGN_ID),
            _setting(org, value, setting_key='default_' + billing.ENTITLEMENT_SETTING),
        ])
    assert h.get('billing', '/api/billing')['usage']['departments']['limit'] == 3
    with transaction(h.app.state.engine, write=True) as db:
        db.add(_setting(org, None, state='inherit'))
    assert h.get('billing', '/api/billing')['usage']['departments']['limit'] == 3


@pytest.mark.parametrize('changes', [
    {'state': 'locked'}, {'locked_by': 'organisation:synthetic'}, {'state': 'inherit'},
    {'value': ['private-marker']}, {'value': {'organisation_id': 'private-marker'}},
])
def test_invalid_rows_never_fall_back_to_an_unlimited_agreement(h, changes):
    org = h.seed['organisation_id']
    choose(h, save_plan(h, limits={}), trial=True)
    with transaction(h.app.state.engine, write=True) as db:
        value = {**_binding(billing._subscription(db, org)), 'choices': {'solver_jobs': 1}}
        db.add(_setting(org, value, **changes))
    for error in (h.get('billing', '/api/billing', status=409)['error'], add_person(h, status=409)):
        assert error['code'] == 'ENTITLEMENT_INVALID'
        assert 'private-marker' not in json.dumps(error)
    with transaction(h.app.state.engine) as db:
        result = admit_job(db, org, 'generation')
        assert (result.allowed, result.code, result.limit) == (False, 'ENTITLEMENT_INVALID', None)


def test_invalid_override_allows_leaving_date_edits_and_deactivation_but_denies_reactivation(h, monkeypatch):
    freeze_clock(monkeypatch, CREATED)
    choose(h, save_plan(h, limits={}), trial=True)
    person = add_person(h)['record']
    today = today_of(h)
    later = str(today + timedelta(days=30))
    _override(h, choices={'people': False})

    leaving = save_person(h, person, active=False, inactive_from=later)
    moved = save_person(h, leaving, inactive_from=str(today + timedelta(days=31)))
    back = save_person(h, moved, active=True, inactive_from=None)
    off = save_person(h, back, active=False)
    assert not off['active'] and off['inactive_from'] == str(today)
    former = save_person(h, off, inactive_from=str(today - timedelta(days=1)))
    assert save_person(h, former, 409, inactive_from=later) == 'ENTITLEMENT_INVALID'
    assert save_person(h, former, 409, active=True, inactive_from=None) == 'ENTITLEMENT_INVALID'


@pytest.mark.parametrize('terms', [{}, {'interval': 'private-marker'}, {'interval': ['month']}])
def test_invalid_paid_interval_denies_admission_without_guessing_a_period(h, terms):
    org = h.seed['organisation_id']
    paid = choose(h, save_plan(h))['subscription']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.OrganisationSubscription, paid['id'])
        row.terms = {key: value for key, value in row.terms.items() if key != 'interval'} | terms
    with transaction(h.app.state.engine) as db:
        denied = admit_job(db, org, 'generation')
        assert (denied.allowed, denied.code) == (False, 'ENTITLEMENT_INVALID')
        assert denied.period_start is None and denied.period_end is None
    error = h.get('billing', '/api/billing', status=409)['error']
    assert error['code'] == 'ENTITLEMENT_INVALID' and 'private-marker' not in json.dumps(error)


def test_generic_settings_cannot_read_write_or_reset_the_reserved_key(h):
    org = h.seed['organisation_id']
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, org)
        with pytest.raises(Problem) as error:
            hierarchical_settings.resolve(db, org, billing.ENTITLEMENT_SETTING)
        assert error.value.code == 'SETTING_KEY_INVALID'
        for state in ('inherit', 'override', 'locked'):
            with pytest.raises(Problem) as error:
                hierarchical_settings.upsert(db, organisation_id=org, scope_type='organisation', scope_id=org,
                                             setting_key=billing.ENTITLEMENT_SETTING, state=state,
                                             value=None if state == 'inherit' else 'UTC')
            assert error.value.code == 'SETTING_KEY_INVALID'
        assert db.scalar(select(m.HierarchicalSetting.id).filter_by(setting_key=billing.ENTITLEMENT_SETTING)) is None


@pytest.mark.parametrize('changes', [{'organisation_id': FOREIGN_ID}, {'choices': {'people': False}}])
def test_invalid_orphan_blocks_people_and_department_growth_but_allows_deactivation(h, changes):
    name_test_administrators(h)
    person = add_person(h)['record']
    value = payload(h)
    fingerprint = token(h, value)
    org = h.seed['organisation_id']
    with transaction(h.app.state.engine, write=True) as db:
        assert billing._subscription(db, org) is None
        db.add(_setting(org, {**OVERRIDE, 'organisation_id': org, **changes}))
    denied = h.command('operator', 'department.create', value, expected_fingerprint=fingerprint, status=409)
    for error in (denied['error'], preview(h, value, status=409)['error'], add_person(h, 'New colleague', status=409)):
        assert error['code'] == 'ENTITLEMENT_INVALID' and FOREIGN_ID not in json.dumps(error)
    off = save_person(h, person, active=False)
    assert not off['active']
    assert save_person(h, off, 409, active=True, inactive_from=None) == 'ENTITLEMENT_INVALID'


@pytest.mark.parametrize('orphan', [False, True])
def test_absent_subscription_allows_growth_with_or_without_a_valid_orphan(h, orphan):
    name_test_administrators(h)
    org = h.seed['organisation_id']
    if orphan:
        with transaction(h.app.state.engine, write=True) as db:
            db.add(_setting(org, {**OVERRIDE, 'organisation_id': org, 'agreement': 0,
                                  'choices': {'people': 1, 'departments': 1, 'solver_jobs': 1}}))
    view = h.get('billing', '/api/billing')
    assert view['subscription'] is None and view['usage']['people']['limit'] is None
    off = save_person(h, add_person(h)['record'], active=False)
    assert save_person(h, off, active=True, inactive_from=None)['active']
    value = payload(h)
    assert h.command('operator', 'department.create', value, expected_fingerprint=token(h, value))['created']
    with transaction(h.app.state.engine) as db:
        assert admit_job(db, org, 'generation').limit is None


def test_sparse_legacy_paid_limits_do_not_bind_a_trial_at_agreement_zero(h):
    org = h.seed['organisation_id']
    paid = choose(h, save_plan(h))['subscription']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.OrganisationSubscription, paid['id'])
        row.agreement = 0
        row.terms = {**row.terms, 'limits': {'departments': 4}}
        db.add(_setting(org, {**_binding(row), 'phase': 'trial', 'trial_revision': row.revision,
                              'choices': {'departments': 2}}))
    assert h.get('billing', '/api/billing')['usage']['departments']['limit'] == 4
    with transaction(h.app.state.engine, write=True) as db:
        row = billing._subscription(db, org)
        db.scalar(select(m.HierarchicalSetting)).value = {**_binding(row), 'choices': {'departments': 2}}
    assert h.get('billing', '/api/billing')['usage']['departments']['limit'] == 2
    with transaction(h.app.state.engine) as db:
        assert admit_job(db, org, 'generation').limit is None


def test_foreign_payload_is_refused_without_affecting_the_owning_tenant(tenants):  # noqa: F811
    h, owner, other, _ = tenants
    here, there = h.seed['organisation_id'], other['organisation_id']
    role = OTHER + 'admin'
    with transaction(owner, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed['identities']['admin'], department_id=h.seed['department_id'],
                             role=s.BILLING_ROLE, starts_on=date(2020, 1, 1)))
        db.add(m.RoleBinding(identity_id=other['identities'][role], department_id=other['department_id'],
                             role=s.BILLING_ROLE, starts_on=date(2020, 1, 1)))
        plan = m.BillingPlan(**{**PLAN, 'limits': {'departments': 4, 'solver_jobs': 3}})
        db.add(plan)
        db.flush()
        shown = {'id': plan.id, 'revision': plan.revision}
    choose(h, shown, role='admin', trial=True)
    choose(h, shown, role=role, trial=True)
    with transaction(owner, write=True) as db:
        value = {**_binding(billing._subscription(db, here)), 'choices': {'departments': 2, 'solver_jobs': 1}}
        db.add(_setting(here, value))
    assert h.get('admin', '/api/billing')['usage']['departments']['limit'] == 2
    assert h.get(role, '/api/billing')['usage']['departments']['limit'] == 4
    with transaction(h.app.state.engine) as db:
        assert admit_job(db, there, 'generation').limit == 3
        with pytest.raises(Problem) as error:
            billing.effective_limits(db, here, None)
        assert error.value.code == 'SETTING_AUTH_REQUIRED'
    with transaction(owner, write=True) as db:
        db.add(_setting(there, value))
    denied = h.get(role, '/api/billing', status=409)['error']
    assert denied['code'] == 'ENTITLEMENT_INVALID' and here not in json.dumps(denied)
    with transaction(h.app.state.engine) as db:
        assert admit_job(db, there, 'generation').code == 'ENTITLEMENT_INVALID'
    with transaction(getattr(h, 'worker_engine', h.app.state.engine)) as db:
        assert admit_job(db, here, 'generation').limit == 1
