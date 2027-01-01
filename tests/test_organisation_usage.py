"""Organisation usage: totals reconcile to each organisation's own jobs and carry no job content."""
from datetime import UTC, datetime, timedelta
from functools import partial
import json
import sys

import pytest
from sqlalchemy import insert

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.organisation_usage import organisation_usage
from packages.domain.usage import JobUsage, summarise_usage

from .test_backend_scale import measure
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
    return workspace.id


def test_each_organisation_reads_only_its_own_jobs(tenants):
    h, owner, other, sibling = tenants
    mine, theirs = h.seed["organisation_id"], other["organisation_id"]
    admin, their_admin = h.seed["identities"]["admin"], other["identities"]["b_admin"]
    receipt = {"phase_timings": {"request_preparation_seconds": 2.5}, "search_elapsed_seconds": 40,
               "additions": [SECRET]}
    first_claim = {"attempt": 1, "started_at": (CREATED + timedelta(seconds=7)).isoformat()}
    with transaction(owner, write=True) as db:
        add_job(db, h.seed["department_id"], admin, "succeeded", 1, started=3, result=receipt)
        add_job(db, sibling["id"], admin, "failed", 3, started=900, history=[first_claim, first_claim])
        # The first claim is missing and booleans are not measured seconds.
        add_job(db, sibling["id"], admin, "failed", 2, started=900, result={"search_elapsed_seconds": True})
        add_job(db, h.seed["department_id"], admin, "queued", 0, kind="validation")
        add_job(db, other["department_id"], their_admin, "succeeded", 1, started=11,
                result={"search_elapsed_seconds": 5})

    with transaction(owner) as db:
        usage = organisation_usage(db, mine, starts=CREATED.date(), ends=CREATED.date() + timedelta(days=30))
        pages = [organisation_usage(db, mine, starts=CREATED.date(), ends=CREATED.date() + timedelta(days=30),
                                    offset=offset, limit=2) for offset in (0, 2, 4)]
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
    for full in (usage, other_usage):
        assert full["period_totals"] == {key: value for key, value in full.items()
                                         if key not in {"period_totals", "pagination", "period"}}
    assert [page["jobs"] for page in pages] == [2, 2, 0]
    assert [page["pagination"]["has_more"] for page in pages] == [True, False, False]
    for page in pages:
        assert page["period_totals"] == usage["period_totals"]
        assert page["pagination"]["total"] == page["period_totals"]["jobs"] == 4
    assert sum(page["retries"] for page in pages) == 3
    assert pages[-1]["by_kind_status"] == {} and pages[-1]["queue_seconds"]["total"] is None
    assert SECRET not in json.dumps([usage, other_usage, pages])


@pytest.mark.postgres
@pytest.mark.parametrize("tenants", ["postgres"], indirect=True)
def test_large_billing_period_keeps_page_totals_and_sql_bounded(tenants, capfd):
    h, owner, other, _sibling = tenants
    department, admin = h.seed["department_id"], h.seed["identities"]["admin"]
    generated, failed, limit = 2500, 37, 100
    total = generated + failed
    with transaction(owner, write=True) as db:
        workspace = add_job(db, department, admin, "succeeded", 1, created_at=CREATED - timedelta(days=1))
        add_job(db, other["department_id"], other["identities"]["b_admin"], "succeeded", 8, started=99)
        rows = []
        for i in reversed(range(total)):
            created = CREATED + timedelta(minutes=15 * i)
            retry = i < generated
            history = [{"attempt": n, "started_at": (created + timedelta(seconds=delay)).isoformat(),
                        "status": "failed", "worker_id": SECRET} for n, delay in ((1, 3), (2, 60))]
            rows.append({
                "id": f"usage-{i}", "department_id": department, "workspace_id": workspace, "requested_by": admin,
                "kind": "generation" if retry else "validation", "status": "succeeded" if retry else "failed",
                "input_fingerprint": "0" * 64, "input_snapshot": {"note": SECRET}, "created_at": created,
                "attempts": 3 if retry else 1, "started_at": created + timedelta(seconds=120 if retry else 9),
                "read_metadata": {"attempt_history": history} if retry else {},
                "result": {"phase_timings": {"request_preparation_seconds": 0.5}, "search_elapsed_seconds": 7}
                          if retry else {},
            })
        db.execute(insert(m.Job), rows)

    def expected(successes, failures):
        count = successes + failures
        kinds = {}
        if successes:
            kinds["generation"] = {"succeeded": successes}
        if failures:
            kinds["validation"] = {"failed": failures}

        def metric(measured, seconds):
            return {"measured": measured, "missing": count - measured, "estimated": 0,
                    "total": seconds if measured else None, "estimated_total": None}

        return {"jobs": count, "retries": 2 * successes, "by_kind_status": kinds,
                "queue_seconds": metric(count, 3 * successes + 9 * failures),
                "preparation_seconds": metric(successes, 0.5 * successes),
                "search_seconds": metric(successes, 7 * successes)}

    client = h.client("billing")
    path = "/api/billing/usage"
    small, baseline = measure(h, "usage-single", partial(client.get, path, params={"from": "2026-09-01"}))
    assert small.status_code == 200 and small.json()["jobs"] == 1
    for name, offset, page in (("first", 0, expected(limit, 0)), ("late", generated, expected(0, failed)),
                               ("empty", total, expected(0, 0))):
        params = {"from": "2026-10-01", "to": "2026-11-01", "offset": offset, "limit": limit}
        response, timing = measure(h, f"usage-{name}", partial(client.get, path, params=params))
        # Keep individual GET measurements visible in hosted pytest logs under xdist.
        with capfd.disabled():
            print(f"billing-usage jobs={total} page={name} {timing}", file=sys.stderr, flush=True)
        assert response.status_code == 200, response.text
        assert 0 < timing["sql"]["SELECT"] <= baseline["sql"]["SELECT"]
        assert response.json() == {
            **page, "period_totals": expected(generated, failed),
            "period": {"starts_on": params["from"], "ends_on": params["to"]},
            "pagination": {"limit": limit, "offset": offset, "total": total, "has_more": offset == 0},
        }


def test_terminal_entitlement_rejections_do_not_consume_usage_or_quota(tenants):
    h, owner, _other, _sibling = tenants
    organisation_id = h.seed["organisation_id"]
    admin = h.seed["identities"]["admin"]
    with transaction(owner, write=True) as db:
        add_job(db, h.seed["department_id"], admin, "failed", 1,
                error_code="ENTITLEMENT_QUOTA_EXCEEDED")
        add_job(db, h.seed["department_id"], admin, "succeeded", 1)
    with transaction(owner) as db:
        usage = organisation_usage(db, organisation_id, starts=CREATED.date(),
                                   ends=CREATED.date() + timedelta(days=30))
    assert usage["jobs"] == 1
    assert usage["pagination"]["total"] == 1
    assert usage["period_totals"]["by_kind_status"] == {"generation": {"succeeded": 1}}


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
    assert usage["period_totals"]["jobs"] == 2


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
        assert (stopped.status, stopped.error_code) == ("failed", "ENTITLEMENT_INVALID")
    usage = h.get("billing", "/api/billing/usage")
    assert "generation" not in usage["by_kind_status"]
    assert usage["period_totals"] == summarise_usage([])
    assert h.get("staff", "/api/billing/usage", status=403)["error"]["code"] == "FORBIDDEN"


def test_usage_pages_and_quotas_separate_job_kinds(h, monkeypatch):
    from .clock_support import freeze_clock
    from .test_billing_plans import choose, save_plan
    from apps.api.services.organisation_usage import admit_job

    now = freeze_clock(monkeypatch, CREATED)
    choose(h, save_plan(h, limits={"api_jobs": 1, "solver_jobs": 1, "ai_jobs": 1}), trial=True)
    department, admin = h.seed["department_id"], h.seed["identities"]["admin"]
    with transaction(h.app.state.engine, write=True) as db:
        def add(kind, delta):
            add_job(db, department, admin, "succeeded", 1, kind=kind, created_at=now + timedelta(microseconds=delta))
        add("generation", 0)
        org = h.seed["organisation_id"]
        assert admit_job(db, org, "validation", when=now).allowed
        assert not admit_job(db, org, "generation", when=now).allowed
        add("validation", 1)
        assert not admit_job(db, org, "feasibility", when=now).allowed
        assert admit_job(db, org, "score_check", when=now).allowed
        profile = m.AiProviderProfile(department_id=department, created_by=admin, kind="openai_chat",
                                      name=SECRET, model=SECRET, base_url="https://example.invalid")
        db.add(profile)
        db.flush()
        for error in (None, "ENTITLEMENT_QUOTA_EXCEEDED"):
            db.add(m.ScoreCheckExtractionJob(department_id=department, requested_by=admin, profile_id=profile.id,
                                             kind="test", state="failed" if error else "completed", error_code=error,
                                             created_at=now + timedelta(seconds=1), started_at=now + timedelta(seconds=6),
                                             result={"note": SECRET}))
        used = {kind: admit_job(db, org, kind, when=now).used for kind in ("generation", "validation", "score_check")}
    page = h.get("billing", "/api/billing/usage?limit=1&offset=1")
    assert page["pagination"] == {"limit": 1, "offset": 1, "total": 3, "has_more": True}
    assert page["by_kind_status"] == {"validation": {"succeeded": 1}}
    last = h.get("billing", "/api/billing/usage?limit=1&offset=2")
    assert last["pagination"] == {"limit": 1, "offset": 2, "total": 3, "has_more": False}
    assert last["by_kind_status"] == {"score_check": {"completed": 1}}
    assert last["queue_seconds"]["total"] == 5 and page["queue_seconds"]["total"] is None
    totals = page["period_totals"]
    assert totals == last["period_totals"]
    assert totals["by_kind_status"] == {"generation": {"succeeded": 1}, "validation": {"succeeded": 1},
                                        "score_check": {"completed": 1}}
    assert {kind: sum(counts.values()) for kind, counts in totals["by_kind_status"].items()} == used
    assert totals["jobs"] == sum(used.values()) == 3
    assert totals["queue_seconds"] == {"measured": 1, "estimated": 0, "missing": 2, "total": 5, "estimated_total": None}
    assert SECRET not in json.dumps([page, last])
    assert h.get("billing", "/api/billing/usage?from=2026-01-01&to=2025-12-31",
                 status=422)["error"]["code"] == "USAGE_PERIOD_INVALID"
