"""Regression coverage for the forced-RLS tenant discovery boundary."""
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from apps.api.db import OrganisationContextError, bind_organisation, bind_session_token


def test_first_tenant_bind_inside_savepoint_fails_closed_and_bound_context_survives_rollback():
    engine = create_engine("sqlite://")
    organisation_id = str(uuid4())
    with Session(engine) as db, db.begin():
        savepoint = db.begin_nested()
        with pytest.raises(OrganisationContextError):
            bind_organisation(db, organisation_id, allow_nested=True)
        savepoint.rollback()
        assert db.info.get("rota_organisation_id") is None

        bind_organisation(db, organisation_id)
        savepoint = db.begin_nested()
        savepoint.rollback()
        assert db.info["rota_organisation_id"] == organisation_id


def test_pre_auth_token_context_cannot_switch_credentials():
    engine = create_engine("sqlite://")
    with Session(engine) as db, db.begin():
        bind_session_token(db, "a" * 64)
        with pytest.raises(OrganisationContextError):
            bind_session_token(db, "b" * 64)
