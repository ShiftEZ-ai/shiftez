"""Organisation usage: totals reconcile to each organisation's own jobs and carry no job content."""
from datetime import datetime, timedelta, timezone
import json

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.organisation_usage import organisation_usage
from packages.domain.usage import JobUsage, summarise_usage

from .test_organisation_isolation import tenants  # noqa: F401 (two organisations on SQLite and PostgreSQL)

CREATED = datetime(2026, 10, 1, 8, tzinfo=timezone.utc)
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


def test_usage_period_uses_organisation_midnight_across_dst(tenants):
    h, owner, _other, _sibling = tenants
    organisation_id = h.seed["organisation_id"]
    admin = h.seed["identities"]["admin"]
    with transaction(owner, write=True) as db:
        db.get(m.Organisation, organisation_id).timezone = "Europe/Berlin"
        # The first two rows fall inside the local period. The final row is
        # exactly local midnight on 2 April and is excluded by the end bound.
        add_job(db, h.seed["department_id"], admin, "succeeded", 1,
                created_at=datetime(2026, 3, 28, 23, 30, tzinfo=timezone.utc))
        add_job(db, h.seed["department_id"], admin, "succeeded", 1,
                created_at=datetime(2026, 4, 1, 21, 59, tzinfo=timezone.utc))
        add_job(db, h.seed["department_id"], admin, "succeeded", 1,
                created_at=datetime(2026, 4, 1, 22, tzinfo=timezone.utc))
    with transaction(owner) as db:
        usage = organisation_usage(db, organisation_id, starts=datetime(2026, 3, 29, tzinfo=timezone.utc).date(),
                                   ends=datetime(2026, 4, 2, tzinfo=timezone.utc).date())
    assert usage["jobs"] == 2
