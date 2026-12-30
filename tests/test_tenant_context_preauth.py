"""Regression coverage for the forced-RLS tenant discovery boundary."""
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from apps.api.auth import Actor
from apps.api.db import (OrganisationContextError, bind_organisation, bind_platform_scope, bind_session_token,
                         bind_worker_queue_scope, clear_organisation)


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


def test_platform_scope_requires_the_explicit_platform_permission_and_replaces_home_tenant():
    engine = create_engine("sqlite://")
    home = str(uuid4())
    operator = Actor("identity", "department", home, "Synthetic operator", frozenset({"operator"}), None, "session")
    denied = Actor("identity", "department", home, "Synthetic operator", frozenset({"staff"}), None, "session")
    with Session(engine) as db, db.begin():
        bind_organisation(db, home)
        clear_organisation(db)
        with pytest.raises(OrganisationContextError):
            bind_platform_scope(db, denied)
        bind_platform_scope(db, operator)
        assert db.info["rota_platform_scope"] == "platform.organisations"


def test_worker_queue_scope_cannot_widen_a_bound_tenant_transaction():
    engine = create_engine("sqlite://")
    with Session(engine) as db, db.begin():
        bind_organisation(db, str(uuid4()))
        with pytest.raises(OrganisationContextError):
            bind_worker_queue_scope(db)


def test_platform_and_worker_scopes_are_mutually_exclusive_and_tenant_binding_clears_them():
    engine = create_engine("sqlite://")
    home = str(uuid4())
    operator = Actor("identity", "department", home, "Synthetic operator", frozenset({"operator"}), None, "session")
    with Session(engine) as db, db.begin():
        bind_platform_scope(db, operator)
        with pytest.raises(OrganisationContextError):
            bind_worker_queue_scope(db)
        bind_organisation(db, home)
        assert "rota_platform_scope" not in db.info
        clear_organisation(db)
        bind_worker_queue_scope(db)
        assert db.info["rota_worker_queue_scope"] == "worker.queue"
        with pytest.raises(OrganisationContextError):
            bind_platform_scope(db, operator)
