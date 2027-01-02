"""The hourly invoice pass with independent synthetic tenant transactions."""
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.exc import SQLAlchemyError

from apps.api import schema
from apps.api.errors import Problem
from apps.api.services import checkouts, invoices
from apps.worker import main as worker


@pytest.fixture
def sweep(monkeypatch):
    engine, db = Mock(), Mock()
    db.scalars.return_value = ["a", "b", "c"]
    db.get.return_value = SimpleNamespace(paused_at=None, timezone="UTC")
    state = SimpleNamespace(engine=engine, db=db, current=True, issued=[], synced=[])

    def accepted(session):
        assert session is db
        if state.current is None:
            raise SQLAlchemyError()
        return state.current

    def write(organisation, operation):
        db.tenant = organisation
        return operation(db)

    def issue(session, organisation, day):
        assert session.tenant == organisation
        state.issued.append(organisation)
        return 1

    def sync(engine, organisation, settings, **kwargs):
        state.synced.append(organisation)

    monkeypatch.setattr(schema, "accepts_schema", accepted)
    monkeypatch.setattr(worker, "transaction", lambda engine: nullcontext(db))
    monkeypatch.setattr(worker, "organisation_engine", lambda engine, organisation: organisation)
    monkeypatch.setattr(worker, "retry_write", write)
    monkeypatch.setattr(worker, "_touch_alive_file", lambda: None)
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: 100))
    monkeypatch.setattr(invoices, "issue_due", issue)
    monkeypatch.setattr(checkouts, "sync", sync)
    return state


@pytest.mark.parametrize("stage", ["start", "next_tenant", "sync", "flush"])
@pytest.mark.parametrize("current,code", [(False, "MIGRATION_REQUIRED"), (None, "DATABASE_NOT_READY")])
def test_shared_refusal_aborts_the_pass_without_marking_success(sweep, monkeypatch, stage, current, code):
    def change():
        sweep.current = current

    def sync(engine, organisation, settings, **kwargs):
        sweep.synced.append(organisation)
        change()
        if stage == "sync":
            schema.require_current_schema(sweep.db)

    if stage == "start":
        change()
    elif stage == "flush":
        sweep.db.flush.side_effect = change
    else:
        monkeypatch.setattr(checkouts, "sync", sync)
    with pytest.raises(Problem) as error:
        worker.issue_invoices(sweep.engine, object())
    assert error.value.code == code
    assert sweep.issued == ([] if stage == "start" else ["a"])
    assert sweep.synced == ([] if stage in ("start", "flush") else ["a"])
    assert sweep.engine not in worker._invoices_issued
    assert worker._payment_lookup_ended.get(sweep.engine) == ("a" if stage == "next_tenant" else None)


def test_provider_error_is_local_and_completed_pass_stays_hourly(sweep, monkeypatch):
    def sync(engine, organisation, settings, **kwargs):
        sweep.synced.append(organisation)
        if organisation == "b":
            raise Problem(502, "PAYMENT_PROVIDER_UNAVAILABLE", "Synthetic outage")

    monkeypatch.setattr(checkouts, "sync", sync)
    assert worker.issue_invoices(sweep.engine, object()) == 3
    assert worker.issue_invoices(sweep.engine, object()) == 0
    assert sweep.issued == sweep.synced == ["a", "b", "c"]
