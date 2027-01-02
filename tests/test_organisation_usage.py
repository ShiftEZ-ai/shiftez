"""Organisation usage: totals reconcile to each organisation's own jobs and carry no job content."""
from datetime import UTC, datetime, timedelta
import json

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.organisation_usage import _job_count, admit_job, organisation_usage
from packages.domain.usage import JobUsage, summarise_usage

from .test_postgres_roles import runtime  # noqa: F401 (runtime role for the PostgreSQL fixture)
from .test_organisation_isolation import tenants  # noqa: F401 (two organisations on SQLite and PostgreSQL)

CREATED = datetime(2026, 10, 1, 8, tzinfo=UTC)
SECRET = "synthetic-content-marker"


def test_repeated_receipts_count_once_and_unmeasured_stays_none():
    first = JobUsage("a", "generation", "running", 1, queue_seconds=4)
    final = JobUsage("a", "generation", "succeeded", 2, queue_seconds=4, search_seconds=30)
    other = JobUsage("b", "validation", "queued", 0)
    totals = summarise_usage([first, final, final, first, other, other])
    assert totals == summarise_usage([final, other])
    assert totals["jobs"] == 2 and totals["retries"] == 1
    assert totals["by_kind_status"] == {"generation": {"succeeded": 1}, "validation": {"queued": 1}}
    assert totals["queue_seconds"] == {"measured": 1, "estimated": 0, "missing": 1, "total": 4.0, "estimated_total": None}
    assert totals["preparation_seconds"] == {"measured": 0, "estimated": 0, "missing": 2, "total": None, "estimated_total": None}
    unusable = [JobUsage(str(n), "generation", "failed", 1, search_seconds=value)
                for n, value in enumerate((None, True, -1, float("nan"), "5"))]
    assert summarise_usage(unusable)["search_seconds"] == {
        "measured": 0, "estimated": 0, "missing": 5, "total": None, "estimated_total": None}


def add_job(db, department_id, identity_id, status, attempts, *, started=None, history=None, result=None,
            error_code=None, kind="generation", created_at=CREATED):
    workspace = m.Workspace(department_id=department_id, name=SECRET, starts_on=CREATED.date(),
                            ends_on=CREATED.date() + timedelta(days=7), created_by=identity_id,
                            last_edited_by=identity_id)
    db.add(workspace)
    db.flush()
    db.add(m.Job(department_id=department_id, workspace_id=workspace.id, requested_by=identity_id, kind=kind,
                 status=status, attempts=attempts, input_fingerprint="0" * 64, input_snapshot={"note": SECRET},
                 result=result, error_code=error_code,
                 read_metadata={"attempt_history": history} if history else {},
                 created_at=created_at, started_at=created_at + timedelta(seconds=started) if started is not None else None))


def test_each_organisation_reads_only_its_own_jobs(tenants):
    h, owner, other, sibling = tenants
    mine, theirs = h.seed["organisation_id"], other["organisation_id"]
    admin, their_admin = h.seed["identities"]["admin"], other["identities"]["b_admin"]
    receipt = {"phase_timings": {"request_preparation_seconds": 2.5}, "search_elapsed_seconds": 40,
               "additions": [SECRET]}
    first_claim = {"attempt": 1, "started_at": (CREATED + timedelta(seconds=7)).isoformat()}
    with transaction(owner, write=True) as db:
        add_job(db, h.seed["department_id"], admin, "succeeded", 1, started=3, result=receipt)
        add_job(db, sibling["id"], admin, "failed", 3, started=900, history=[first_claim])
        add_job(db, sibling["id"], admin, "failed", 2, started=900)  # first claim no longer recorded
        add_job(db, h.seed["department_id"], admin, "queued", 0, kind="validation")
        add_job(db, other["department_id"], their_admin, "succeeded", 1, started=11,
                result={"search_elapsed_seconds": 5})

    with transaction(owner) as db:
        usage = organisation_usage(db, mine, starts=CREATED.date(), ends=CREATED.date() + timedelta(days=30))
    with transaction(owner) as db:
        other_usage = organisation_usage(db, theirs, starts=CREATED.date(), ends=CREATED.date() + timedelta(days=30))

    assert usage["jobs"] == 4 and usage["retries"] == 3
    assert usage["by_kind_status"] == {"generation": {"succeeded": 1, "failed": 2}, "validation": {"queued": 1}}
    assert usage["queue_seconds"] == {"measured": 2, "estimated": 0, "missing": 2, "total": 10.0, "estimated_total": None}
    assert usage["preparation_seconds"] == {"measured": 1, "estimated": 0, "missing": 3, "total": 2.5, "estimated_total": None}
    assert usage["search_seconds"] == {"measured": 1, "estimated": 0, "missing": 3, "total": 40.0, "estimated_total": None}
    assert usage["pagination"]["total"] == 4
    assert other_usage["jobs"] == 1 and other_usage["retries"] == 0
    assert other_usage["queue_seconds"]["total"] == 11.0 and other_usage["search_seconds"]["total"] == 5.0
    assert other_usage["preparation_seconds"]["total"] is None
    assert SECRET not in json.dumps([usage, other_usage])


def test_terminal_entitlement_rejections_do_not_consume_usage_or_quota(tenants):
    h, owner, other, _sibling = tenants
    organisation_id = h.seed["organisation_id"]
    admin = h.seed["identities"]["admin"]
    starts, ends = CREATED.date(), CREATED.date() + timedelta(days=30)
    with transaction(owner, write=True) as db:
        add_job(db, h.seed["department_id"], admin, "failed", 0,
                error_code="ENTITLEMENT_QUOTA_EXCEEDED")
        add_job(db, h.seed["department_id"], admin, "succeeded", 1)
        add_job(db, h.seed["department_id"], admin, "failed", 1,
                error_code="ENTITLEMENT_INVALID", created_at=CREATED - timedelta(days=2))
        add_job(db, other["department_id"], other["identities"]["b_admin"], "failed", 1,
                error_code="ENTITLEMENT_QUOTA_EXCEEDED")
    with transaction(owner) as db:
        usage = organisation_usage(db, organisation_id, starts=starts, ends=ends)
        assert _job_count(db, db.get(m.Organisation, organisation_id), "solver_jobs", starts, ends) == 1
    assert usage["jobs"] == 1
    assert usage["pagination"]["total"] == 1
    assert usage["by_kind_status"] == {"generation": {"succeeded": 1}}


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize("leases", [1, 2])
def test_refused_requeue_keeps_prior_work_once_in_usage_and_quota(h, leases):
    from apps.api.services.generation_resume import requeue_conflicted_generation
    from apps.worker.main import claim_job, finish_job, recover_job
    from .test_autoschedule_budget_worker import generation_job
    from .test_billing_plans import choose, save_plan

    engine = h.app.state.engine
    job_id = generation_job(h)
    for attempt in range(1, leases + 1):
        with transaction(engine, write=True) as db:
            claim = claim_job(db, kinds=["generation"])
            assert (claim["id"], claim["attempt"]) == (job_id, attempt)
        if attempt < leases:
            with transaction(engine, write=True) as db:
                recover_job(db, db.get(m.Job, job_id))

    with transaction(engine, write=True) as db:
        clash = {"status": "requirements_conflict", "input_fingerprint": claim["input_fingerprint"]}
        assert finish_job(db, claim, clash, None)
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        assert job.status == "succeeded" and job.result["status"] == "requirements_conflict"
        snapshot = {**job.input_snapshot, "diagnostic_proposal": True}
        snapshot.pop("generation_manifest")
        requeue_conflicted_generation(job, snapshot, job.search_control, prepared=None, checkpoint=None)
        assert job.started_at is None and job.attempts == leases
        # Another run used the only slot in the plan chosen before the next claim.
        add_job(db, job.department_id, job.requested_by, "succeeded", 1,
                created_at=job.created_at + timedelta(microseconds=1))
    choose(h, save_plan(h, limits={"solver_jobs": 1}), trial=True)
    with transaction(engine, write=True) as db:
        assert claim_job(db, kinds=["generation"]) is None
        job = db.get(m.Job, job_id)
        assert (job.status, job.error_code) == ("failed", "ENTITLEMENT_QUOTA_EXCEEDED")
        assert job.started_at is None and job.attempts == leases

    page = h.get("billing", "/api/billing/usage?limit=1")
    assert page["pagination"] == {"limit": 1, "offset": 0, "total": 2, "has_more": True}
    assert page["by_kind_status"] == {"generation": {"failed": 1}}
    assert (page["jobs"], page["retries"]) == (1, leases - 1)
    with transaction(engine, write=True) as db:
        org = h.seed["organisation_id"]
        decision = admit_job(db, org, "generation")
        assert not decision.allowed and decision.used == 2
        assert admit_job(db, org, "generation", exclude_job_id=job_id).used == 1


def test_usage_period_uses_organisation_midnight_across_dst(tenants):
    h, owner, _other, _sibling = tenants
    organisation_id = h.seed["organisation_id"]
    admin = h.seed["identities"]["admin"]
    with transaction(owner, write=True) as db:
        db.get(m.Organisation, organisation_id).timezone = "Europe/Berlin"
        # The first two rows fall inside the local period. The final row is
        # exactly local midnight on 2 April and is excluded by the end bound.
        add_job(db, h.seed["department_id"], admin, "succeeded", 1,
                created_at=datetime(2026, 3, 28, 23, 30, tzinfo=UTC))
        add_job(db, h.seed["department_id"], admin, "succeeded", 1,
                created_at=datetime(2026, 4, 1, 21, 59, tzinfo=UTC))
        add_job(db, h.seed["department_id"], admin, "succeeded", 1,
                created_at=datetime(2026, 4, 1, 22, tzinfo=UTC))
    with transaction(owner) as db:
        usage = organisation_usage(db, organisation_id, starts=datetime(2026, 3, 29, tzinfo=UTC).date(),
                                   ends=datetime(2026, 4, 2, tzinfo=UTC).date())
    assert usage["jobs"] == 2


def test_job_admission_separates_resources_and_rechecks_at_claim(h):
    from sqlalchemy import select
    from apps.worker.main import claim_job
    from .test_billing_plans import choose, save_plan

    first, second = h.workspace(), h.workspace()
    choose(h, save_plan(h, limits={"solver_jobs": 1}), trial=True)

    def generate(workspace, status=200):
        return h.command("coordinator", "job.create", {"workspace_id": workspace["id"], "kind": "generation"},
                         revision=workspace["revision"], status=status)

    job = generate(first)["job"]
    denied = generate(second, 429)["error"]
    assert denied["code"] == "ENTITLEMENT_QUOTA_EXCEEDED"
    assert denied["details"]["resource"] == "solver_jobs"
    assert denied["details"]["used"] == 1
    with transaction(h.app.state.engine, write=True) as db:
        row = db.scalar(select(m.OrganisationSubscription))
        row.terms = {**row.terms, "limits": {"solver_jobs": True}}
    assert generate(second, 429)["error"]["code"] == "ENTITLEMENT_INVALID"
    with transaction(h.app.state.engine, write=True) as db:
        assert claim_job(db, kinds=["generation"]) is None
        stopped = db.get(m.Job, job["id"])
        assert (stopped.status, stopped.error_code, stopped.attempts) == ("failed", "ENTITLEMENT_INVALID", 0)
    usage = h.get("billing", "/api/billing/usage")
    assert "generation" not in usage["by_kind_status"]
    assert h.get("staff", "/api/billing/usage", status=403)["error"]["code"] == "FORBIDDEN"


def test_usage_pages_and_quotas_separate_job_kinds(h, monkeypatch):
    from .clock_support import freeze_clock
    from .test_billing_plans import choose, save_plan

    now = freeze_clock(monkeypatch, CREATED)
    choose(h, save_plan(h, limits={"api_jobs": 1, "solver_jobs": 1, "ai_jobs": 1}), trial=True)
    with transaction(h.app.state.engine, write=True) as db:
        def add(kind, delta):
            add_job(db, h.seed["department_id"], h.seed["identities"]["admin"], "succeeded", 1,
                    kind=kind, created_at=now + timedelta(microseconds=delta))
        add("generation", 0)
        org = h.seed["organisation_id"]
        assert admit_job(db, org, "validation", when=now).allowed
        assert not admit_job(db, org, "generation", when=now).allowed
        add("validation", 1)
        assert not admit_job(db, org, "feasibility", when=now).allowed
        assert admit_job(db, org, "score_check", when=now).allowed
    page = h.get("billing", "/api/billing/usage?limit=1&offset=1")
    assert page["pagination"] == {"limit": 1, "offset": 1, "total": 2, "has_more": False}
    assert page["by_kind_status"] == {"validation": {"succeeded": 1}}
    assert h.get("billing", "/api/billing/usage?from=2026-01-01&to=2025-12-31",
                 status=422)["error"]["code"] == "USAGE_PERIOD_INVALID"
