"""Deterministic tenant-isolation proof for the weighted abuse budget."""
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api import abuse_budget
from apps.api import models as m
from apps.api.db import make_engine, transaction
from apps.api.errors import Problem

from .clock_support import freeze_clock


def test_two_organisations_have_independent_weighted_windows(tmp_path, monkeypatch):
    moment = freeze_clock(monkeypatch, datetime(2026, 10, 3, 9, 30, tzinfo=UTC))
    engine = make_engine(f"sqlite:///{tmp_path / 'budget.db'}")
    m.Base.metadata.create_all(engine, tables=[m.Organisation.__table__, m.OrganisationAbuseBudget.__table__])
    first = str(uuid4())
    second = str(uuid4())
    with transaction(engine, write=True) as db:
        db.add(m.Organisation(id=second, name="Synthetic nonclinical organisation", timezone="UTC"))
        db.add(m.Organisation(id=first, name="Synthetic clinical organisation", timezone="UTC"))

    abuse_budget.consume(engine, first, "api", 3, 10, moment=moment)
    abuse_budget.consume(engine, first, "export", 4, 10, moment=moment)
    abuse_budget.consume(engine, second, "api", 10, 10, moment=moment)
    with pytest.raises(Problem) as refused:
        abuse_budget.consume(engine, first, "command", 5, 10, moment=moment)
    assert refused.value.code == "ORGANISATION_BUDGET_EXCEEDED"

    first_usage = abuse_budget.usage(engine, first, 10, moment=moment)
    second_usage = abuse_budget.usage(engine, second, 10, moment=moment)
    assert first_usage["consumed"] == 12
    assert first_usage["categories"] == {"api": 3, "export": 4, "command": 5, "background": 0, "outbound": 0}
    assert second_usage["consumed"] == 10
    assert second_usage["categories"]["api"] == 10

    with engine.connect() as conn:
        organisations = list(conn.scalars(select(m.OrganisationAbuseBudget.organisation_id).distinct()))
    assert set(organisations) == {first, second}


def test_budget_rejects_unknown_category_before_writing(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'budget.db'}")
    m.Base.metadata.create_all(engine, tables=[m.Organisation.__table__, m.OrganisationAbuseBudget.__table__])
    organisation_id = str(uuid4())
    with transaction(engine, write=True) as db:
        db.add(m.Organisation(id=organisation_id, name="Synthetic organisation", timezone="UTC"))
    with pytest.raises(ValueError, match="unknown organisation abuse budget category"):
        abuse_budget.consume(engine, organisation_id, "identity", 1, 10)
