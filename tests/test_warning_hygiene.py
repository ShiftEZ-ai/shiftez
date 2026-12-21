"""Regression guards for high-volume SQLAlchemy and deprecation warning fixes."""
from datetime import date
from types import SimpleNamespace as NS
import warnings

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import SADeprecationWarning, SAWarning
from sqlalchemy.orm import Session, aliased

from apps.api import models as m
from apps.api.services.workspace_access import _workspace_graph_criteria
from apps.worker import main as worker


@pytest.mark.integration
def test_workspace_graph_criteria_preserves_visibility_without_json_deprecation_warnings():
    engine = create_engine("sqlite://")
    m.Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            org = m.Organisation(id="org-1", name="Synthetic Org", timezone="UTC")
            dept = m.Department(id="dept-1", organisation_id=org.id, name="Synthetic Dept")
            owner = m.Identity(id="id-owner", issuer="synthetic", subject="owner", display_name="Owner")
            other = m.Identity(id="id-other", issuer="synthetic", subject="other", display_name="Other")
            shared_ws = m.Workspace(id="ws-shared", department_id=dept.id, name="Shared",
                                    starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 10),
                                    created_by=owner.id, last_edited_by=owner.id)
            private_ws = m.Workspace(id="ws-private", department_id=dept.id, name="Private",
                                     starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 10),
                                     created_by=owner.id, last_edited_by=owner.id)
            db.add_all([org, dept, owner, other, shared_ws, private_ws])
            db.flush()
            shared_access = m.WorkspaceAccessVersion(
                id="acc-shared", workspace_id=shared_ws.id, visibility="shared", purpose="integrated",
                actor_id=owner.id, reason="Shared fixture",
            )
            private_access = m.WorkspaceAccessVersion(
                id="acc-private", workspace_id=private_ws.id, visibility="private", purpose="sandbox",
                actor_id=owner.id, reason="Private fixture",
            )
            db.add_all([shared_access, private_access])
            db.flush()
            shared_ws.access_version_id = shared_access.id
            private_ws.access_version_id = private_access.id
            db.add_all([
                m.Policy(id="pol-dept", department_id=dept.id, name="Dept", kind="min_rest",
                         definition={}, starts_on=date(2026, 10, 1), status="active", active=True,
                         owner="Department", source="synthetic", created_by=owner.id),
                m.Policy(id="pol-shared", department_id=dept.id, name="Shared", kind="min_rest",
                         definition={"workspace_id": shared_ws.id}, starts_on=date(2026, 10, 1),
                         status="active", active=True, owner="Department", source="synthetic", created_by=owner.id),
                m.Policy(id="pol-private", department_id=dept.id, name="Private", kind="min_rest",
                         definition={"workspace_id": private_ws.id}, starts_on=date(2026, 10, 1),
                         status="active", active=True, owner="Department", source="synthetic", created_by=owner.id),
                m.DefinitionHistory(id="hist-dept", department_id=dept.id, kind="policy", object_id="pol-dept",
                                    object_revision=1, snapshot={"definition": {}}, actor_id=owner.id, reason="seed"),
                m.DefinitionHistory(id="hist-shared", department_id=dept.id, kind="policy", object_id="pol-shared",
                                    object_revision=1, snapshot={"workspace_id": shared_ws.id, "definition": {}},
                                    actor_id=owner.id, reason="seed"),
                m.DefinitionHistory(id="hist-private-top", department_id=dept.id, kind="policy",
                                    object_id="pol-private", object_revision=1,
                                    snapshot={"workspace_id": private_ws.id, "definition": {}},
                                    actor_id=owner.id, reason="seed"),
                m.DefinitionHistory(id="hist-private-nested", department_id=dept.id, kind="policy",
                                    object_id="pol-private", object_revision=2,
                                    snapshot={"definition": {"workspace_id": private_ws.id}},
                                    actor_id=owner.id, reason="seed"),
            ])
            db.commit()

        PolicyAlias = aliased(m.Policy)
        HistoryAlias = aliased(m.DefinitionHistory)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with Session(engine) as db:
                cases = [
                    ("id-owner", True, {"pol-dept", "pol-shared", "pol-private"},
                     {"hist-dept", "hist-shared", "hist-private-top", "hist-private-nested"}),
                    ("id-other", True, {"pol-dept", "pol-shared"}, {"hist-dept", "hist-shared"}),
                    ("id-owner", False, {"pol-dept", "pol-shared"}, {"hist-dept", "hist-shared"}),
                    ("id-owner", True, {"pol-dept", "pol-shared", "pol-private"},
                     {"hist-dept", "hist-shared", "hist-private-top", "hist-private-nested"}),
                ]
                for identity_id, planner, expected_policies, expected_history in cases:
                    criteria = _workspace_graph_criteria(identity_id, planner)
                    assert set(db.scalars(select(m.Policy.id).options(*criteria))) == expected_policies
                    assert set(db.scalars(select(PolicyAlias.id).options(*criteria))) == expected_policies
                    assert set(db.scalars(select(m.DefinitionHistory.id).options(*criteria))) == expected_history
                    assert set(db.scalars(select(HistoryAlias.id).options(*criteria))) == expected_history

        sa_deprecations = [w for w in caught if issubclass(w.category, SADeprecationWarning)]
        assert not sa_deprecations, [str(w.message) for w in sa_deprecations]
    finally:
        engine.dispose()


@pytest.mark.integration
def test_worker_describe_handles_missing_payload_ids_without_null_pk_warnings():
    engine = create_engine("sqlite://")
    m.Base.metadata.create_all(engine)
    try:
        identity = NS(id="id-1", person_id=None)
        events = [
            NS(kind="returned", payload={}, event_key="returned:1", department_id="dept-1"),
            NS(kind="review", payload={"action": "submitted"}, event_key="review:1", department_id="dept-1"),
            NS(kind="swap", payload={}, event_key="swap:1:offered", department_id="dept-1"),
            NS(kind="self_approval", payload={"action": "workspace.approve"}, event_key="self:1", department_id="dept-1"),
        ]
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with Session(engine) as db:
                for event in events:
                    title, message = worker.describe(db, event, None, identity)
                    assert isinstance(title, str) and isinstance(message, str)
        null_pk_warnings = [w for w in caught if issubclass(w.category, SAWarning)
                            and "fully NULL primary key" in str(w.message)]
        assert not null_pk_warnings, [str(w.message) for w in null_pk_warnings]
    finally:
        engine.dispose()
