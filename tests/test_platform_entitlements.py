"""An operator can inspect one agreed plan and its counters without reading tenant content."""
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import organisation_usage as usage
from packages.contracts import schemas as s
from packages.domain.entitlements import evaluate_admission

from . import test_organisation_isolation as isolation
from .clock_support import freeze_clock
from .test_accounts import anonymous
from .test_billing_plans import PLAN, add_person, choose, save_plan, shift_dates
from .test_organisation_usage import SECRET, add_job
from .test_platform_organisations import PATH

tenants, runtime = isolation.tenants, isolation.runtime


def path(organisation):
    return f"{PATH}/{organisation}/entitlements"


@pytest.mark.parametrize("used,limit,remaining", [(0, None, None), (0, 2, 2), (1, 2, 1), (2, 2, 0), (3, 2, 0)])
def test_quota_capacity_matches_next_admission(used, limit, remaining):
    counter = usage._quota(used, limit)
    assert counter.model_dump() == {"used": used, "limit": limit, "remaining": remaining}
    assert (remaining != 0) == evaluate_admission("solver_jobs", used, limit).allowed
    assert usage._quota(used, limit, expired=True).remaining == 0


def test_agreement_uses_only_opaque_ids_dates_and_typed_limits():
    assert usage._agreement(None) == (None, s.PlanLimitValues())
    row = SimpleNamespace(terms={"name": SECRET, "description": SECRET, "price_minor": 42,
                                 "limits": {"people": 10}, "interval": "year"},
                          id=str(uuid4()), revision=7, plan_id=str(uuid4()), started_on=date(2026, 1, 1),
                          trial_ends_on=None, activated_on=date(2026, 1, 1), ends_on=None)
    agreement, limits = usage._agreement(row)
    assert agreement.model_dump(mode="json") == {
        "id": row.id, "revision": 7, "plan_id": row.plan_id, "interval": "year", "started_on": "2026-01-01",
        "trial_ends_on": None, "activated_on": "2026-01-01", "ends_on": None,
    }
    assert limits == s.PlanLimitValues(people=10)
    assert s.PlatformQuotaUsage.model_fields.keys() == s.PlanLimitValues.model_fields.keys()


@pytest.mark.parametrize("terms", [
    None, {}, {"limits": None}, {"limits": {"solver_jobs": 0}}, {"limits": {"people": True}},
    {"limits": {"api_jobs": "2"}}, {"limits": {SECRET: 1}}, {"limits": {}, "interval": SECRET},
])
def test_invalid_stored_terms_never_become_unlimited_or_echo_the_input(terms):
    row = SimpleNamespace(terms=terms, id=str(uuid4()), revision=1, plan_id=str(uuid4()), started_on=date(2026, 1, 1),
                          trial_ends_on=None, activated_on=date(2026, 1, 1), ends_on=None)
    with pytest.raises(Problem) as error:
        usage._agreement(row)
    assert (error.value.status, error.value.code, error.value.details) == (409, "ENTITLEMENT_INVALID", None)
    assert SECRET not in error.value.message


def test_entitlements_authorise_before_disclosing_existence(tenants):
    h, _, other, _ = tenants
    target, missing = path(other["organisation_id"]), path(uuid4())
    assert anonymous(h).get(target).status_code == 401
    for role in ("staff", "admin", "billing", "auditor", "b_admin"):
        for url in (target, missing):
            assert h.get(role, url, status=403)["error"]["code"] == "FORBIDDEN"
    assert h.get("operator", missing, status=404)["error"]["code"] == "NOT_FOUND"
    assert h.client("operator").post(target).status_code == 405


def test_saved_terms_and_local_period_match_admission_for_one_organisation(tenants, monkeypatch):
    h, owner, other, sibling = tenants
    now = freeze_clock(monkeypatch, datetime(2026, 10, 29, 23, 30, tzinfo=UTC))
    h.clients.clear()
    target, department = other["organisation_id"], other["department_id"]
    admin = other["identities"]["b_admin"]
    # Berlin's September-to-October period includes the repeated hour. Its end is exclusive.
    start = datetime(2026, 9, 29, 22, tzinfo=UTC)
    end = datetime(2026, 10, 30, 23, tzinfo=UTC)
    with transaction(owner, write=True) as db:
        db.get(m.Organisation, target).timezone = "Europe/Berlin"
        for person, day in zip(other["people"], (date(2026, 10, 30), date(2026, 10, 31)), strict=True):
            row = db.get(m.Person, person)
            row.active, row.inactive_from = False, day
        # The current catalogue terms differ from this subscription in every counter.
        plan = m.BillingPlan(**PLAN, revision=9, description=SECRET)
        db.add(plan)
        db.flush()
        limits = {"people": 1, "departments": 4, "solver_jobs": 1, "api_jobs": 3, "ai_jobs": 2}
        saved = s.PlanTerms(name=SECRET, description=SECRET, currency="EUR", interval="month",
                            price_minor=123456, limits=s.PlanLimitValues(**limits))
        agreement = m.OrganisationSubscription(organisation_id=target, plan_id=plan.id, revision=3,
            terms=saved.model_dump(mode="json"), started_on=date(2026, 8, 31), activated_on=date(2026, 8, 31))
        db.add(agreement)
        for moment in (start - timedelta(microseconds=1), start, end - timedelta(microseconds=1), end):
            add_job(db, department, admin, "failed", 3, created_at=moment)
        add_job(db, department, admin, "failed", 0, created_at=start, error_code="ENTITLEMENT_QUOTA_EXCEEDED")
        for kind in ("validation", "feasibility", "score_check"):
            add_job(db, department, admin, "queued", 0, kind=kind, created_at=now)
        profile = m.AiProviderProfile(department_id=department, kind="openai_chat", base_url="https://example.test",
                                      model=SECRET, name=SECRET, created_by=admin)
        db.add(profile)
        db.flush()
        for code in (None, "ENTITLEMENT_INVALID"):
            db.add(m.ScoreCheckExtractionJob(department_id=department, requested_by=admin, profile_id=profile.id,
                kind="extraction", created_at=now, state="failed", error_code=code, result={"private": SECRET}))
        for local in (h.seed["department_id"], sibling["id"]):
            add_job(db, local, h.seed["identities"]["admin"], "queued", 0, created_at=now)
        add_job(db, sibling["id"], h.seed["identities"]["admin"], "succeeded", 1, created_at=now)

    result = h.get("operator", path(target))
    assert result == {
        "organisation_id": target, "paused": False, "today": "2026-10-30", "status": "active",
        "subscription": {"id": agreement.id, "revision": 3, "plan_id": plan.id, "interval": "month",
                         "started_on": "2026-08-31", "activated_on": "2026-08-31", "trial_ends_on": None, "ends_on": None},
        "job_period_starts_on": "2026-09-30", "job_period_ends_on": "2026-10-31",
        "usage": {
            "people": {"used": 1, "limit": 1, "remaining": 0},
            "departments": {"used": 1, "limit": 4, "remaining": 3},
            "solver_jobs": {"used": 2, "limit": 1, "remaining": 0},
            "api_jobs": {"used": 2, "limit": 3, "remaining": 1},
            "ai_jobs": {"used": 2, "limit": 2, "remaining": 0},
        },
    }
    with transaction(owner, write=True) as db:
        for kind in ("generation", "validation", "score_check"):
            decision = usage.admit_job(db, target, kind, when=now)
            shown = result["usage"][decision.resource]
            assert (decision.used, decision.limit, decision.allowed) == (shown["used"], shown["limit"], shown["remaining"] > 0)
            assert (str(decision.period_start), str(decision.period_end)) == (
                result["job_period_starts_on"], result["job_period_ends_on"])
        # A refused requeue preserves earlier leases. Only the job at the inclusive start counts, once.
        for moment in (start, end):
            add_job(db, department, admin, "failed", 2, created_at=moment, error_code="ENTITLEMENT_QUOTA_EXCEEDED")
    solver = h.get("operator", path(target))["usage"]["solver_jobs"]
    assert solver == {"used": 3, "limit": 1, "remaining": 0}
    with transaction(owner, write=True) as db:
        decision = usage.admit_job(db, target, "generation", when=now)
        assert (decision.used, decision.limit, decision.allowed) == (solver["used"], solver["limit"], False)

    mine = h.get("operator", path(h.seed["organisation_id"]))
    assert mine["status"] == "none" and mine["subscription"] is None
    assert mine["usage"]["solver_jobs"] == {"used": 3, "limit": None, "remaining": None}
    assert mine["usage"]["departments"]["used"] == 2
    assert h.get("operator", "/api/me")["organisation"]["id"] == h.seed["organisation_id"]


def test_expiry_blocks_growth_but_keeps_job_limits_and_calendar_month(h, monkeypatch):
    freeze_clock(monkeypatch, datetime(2026, 10, 15, 12, tzinfo=UTC))
    url = path(h.seed["organisation_id"])
    choose(h, save_plan(h, limits={"api_jobs": 4}), trial=True)
    trial = h.get("operator", url)
    assert trial["status"] == "trial" and trial["usage"]["people"]["remaining"] is None
    shift_dates(h, PLAN["trial_days"])
    ended = h.get("operator", url)
    assert ended["status"] == "trial_ended"
    assert (ended["job_period_starts_on"], ended["job_period_ends_on"]) == ("2026-10-01", "2026-11-01")
    assert ended["usage"]["people"]["remaining"] == ended["usage"]["departments"]["remaining"] == 0
    assert add_person(h, status=409)["code"] == "PLAN_ENDED"
    assert ended["usage"]["api_jobs"] == {"used": 0, "limit": 4, "remaining": 4}
    assert ended["usage"]["ai_jobs"] == {"used": 0, "limit": None, "remaining": None}


def test_paused_and_ended_are_independent_and_invalid_limits_fail_closed(tenants):
    h, owner, other, _ = tenants
    target = other["organisation_id"]
    with transaction(owner, write=True) as db:
        org = db.get(m.Organisation, target)
        org.paused_at, org.paused_reason = m.now(), SECRET
        plan = m.BillingPlan(**PLAN)
        db.add(plan)
        db.flush()
        today = m.now().date()
        db.add(m.OrganisationSubscription(organisation_id=target, plan_id=plan.id,
            terms={"interval": "year", "limits": {"people": 50}}, started_on=today - timedelta(days=365),
            activated_on=today - timedelta(days=365), ends_on=today))
    ended = h.get("operator", path(target))
    assert ended["paused"] and ended["status"] == "ended" and SECRET not in str(ended)
    assert ended["usage"]["people"] == {"used": 2, "limit": 50, "remaining": 0}
    with transaction(owner, write=True) as db:
        row = db.scalar(select(m.OrganisationSubscription).where(m.OrganisationSubscription.organisation_id == target))
        row.terms = {"interval": "year", "limits": {"people": SECRET}}
    refused = h.get("operator", path(target), status=409)
    assert refused["error"]["code"] == "ENTITLEMENT_INVALID" and SECRET not in str(refused)
